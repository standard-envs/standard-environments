import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import type { GateEvidence, RealTrialRecord, VerifierArtifacts } from "@/contracts";
import claudeCodeSample from "@/data/real/sample-claude-code.json";
import codexSample from "@/data/real/sample-codex.json";
import gates from "@/data/real/gates.json";

import type { ModuleCapabilities } from "../types";
import VerifierPanel from "./module";
import { verifierPanelConfigSchema, type VerifierPanelConfig } from "./manifest";

const CODEX = codexSample as unknown as RealTrialRecord;
const CLAUDE = claudeCodeSample as unknown as RealTrialRecord;

const CAPS: ModuleCapabilities = { canWrite: false, canReview: false, isAdmin: false };

function artifactsOf(record: RealTrialRecord): VerifierArtifacts {
  return {
    trialId: record.id,
    reward: record.reward,
    rewardDetails: record.rewardDetails,
    exceptionType: record.exceptionType,
  };
}

function evidenceFor(taskName: string): GateEvidence {
  const task = gates.tasks.find((t) => t.taskName === taskName);
  return { taskName, runs: (task?.runs ?? []) as GateEvidence["runs"] };
}

function renderPanel(
  verifier: VerifierArtifacts,
  gateEvidence: GateEvidence,
  overrides: Partial<VerifierPanelConfig> = {},
) {
  return render(
    <VerifierPanel
      instanceId="vp"
      config={verifierPanelConfigSchema.parse(overrides) as VerifierPanelConfig}
      data={{ verifier, gateEvidence }}
      actions={{}}
      capabilities={CAPS}
    />,
  );
}

const NO_GATE: GateEvidence = { taskName: "t", runs: [] };

describe("the headline score", () => {
  it("shows the real aggregate for a passing run", () => {
    renderPanel(artifactsOf(CODEX), NO_GATE);
    expect(screen.getByLabelText("trial reward")).toHaveTextContent("1.00");
  });

  it("keeps a fractional dimension score distinct from a zero aggregate", () => {
    // Real claude-code output on this task: mean_score 0.857, reward 0.0.
    // Showing only one of the two would erase the fact that most criteria
    // passed and the aggregation still failed the run.
    renderPanel(artifactsOf(CLAUDE), NO_GATE);
    expect(screen.getByText("0.00")).toBeInTheDocument();
    expect(screen.getByText("0.86")).toBeInTheDocument();
  });

  it("renders a void trial as a dash, never a zero", () => {
    // SPEC R9: a void produced no reward file and must not be drawn as 0.00,
    // because a zero is a *score* and a void is the absence of one.
    renderPanel(
      { trialId: "t", reward: null, rewardDetails: null, exceptionType: "RewardFileNotFoundError" },
      NO_GATE,
    );
    expect(screen.getByLabelText("trial reward")).toHaveTextContent("—");
    expect(screen.queryByText("0.00")).not.toBeInTheDocument();
    expect(screen.getByText(/RewardFileNotFoundError/)).toBeInTheDocument();
    expect(screen.getByText(/Excluded from metrics/)).toBeInTheDocument();
  });
});

describe("criteria", () => {
  it("lists every real criterion with its judged answer", () => {
    renderPanel(artifactsOf(CODEX), NO_GATE);
    for (const criterion of CODEX.rewardDetails?.mean_score.criteria ?? []) {
      expect(screen.getByText(criterion.description as string)).toBeInTheDocument();
    }
    expect(screen.getAllByText(/judged "yes"/).length).toBeGreaterThan(0);
  });

  it("expands a failing criterion by default and collapses passing ones", () => {
    renderPanel(artifactsOf(CLAUDE), NO_GATE, { collapsePassing: true });
    const failing = (CLAUDE.rewardDetails?.mean_score.criteria ?? []).filter((c) => c.value < 1);
    const passing = (CLAUDE.rewardDetails?.mean_score.criteria ?? []).filter((c) => c.value >= 1);
    expect(failing.length).toBeGreaterThan(0);
    expect(passing.length).toBeGreaterThan(0);

    // The failure's reasoning is on screen; the pass's is behind a click.
    expect(screen.getByText(failing[0].reasoning as string)).toBeInTheDocument();
    expect(screen.queryByText(passing[0].reasoning as string)).not.toBeInTheDocument();
  });

  it("reveals a passing criterion's reasoning on click", async () => {
    const user = userEvent.setup();
    renderPanel(artifactsOf(CODEX), NO_GATE, { collapsePassing: true });
    const criterion = (CODEX.rewardDetails?.mean_score.criteria ?? [])[0];

    expect(screen.queryByText(criterion.reasoning as string)).not.toBeInTheDocument();
    await user.click(screen.getByText(criterion.description as string));
    expect(screen.getByText(criterion.reasoning as string)).toBeInTheDocument();
  });

  it("warns when a reported score disagrees with its own criteria", () => {
    renderPanel(
      {
        trialId: "t",
        reward: { reward: 1 },
        rewardDetails: {
          mean_score: {
            score: 1,
            criteria: [
              { id: "a", name: "a", value: 1, weight: 1 },
              { id: "b", name: "b", value: 0, weight: 1 },
            ],
          },
        },
        exceptionType: null,
      },
      NO_GATE,
    );
    expect(screen.getByText(/does not equal the weighted mean/)).toBeInTheDocument();
    expect(screen.getByText("criteria give 0.50")).toBeInTheDocument();
  });
});

describe("the gate ladder", () => {
  it("renders real nop and oracle rungs as passing", () => {
    renderPanel(artifactsOf(CODEX), evidenceFor("ge/gate-probe"));
    expect(screen.getByText("passing")).toBeInTheDocument();
    expect(screen.getByText(/nop — do nothing/)).toBeInTheDocument();
    expect(screen.getByText(/oracle — run solution/)).toBeInTheDocument();
    expect(screen.getByText(/a solution path exists and the task is gradeable/)).toBeInTheDocument();
  });

  it("prints a dash for a rung that never ran, not a zero", () => {
    renderPanel(artifactsOf(CODEX), NO_GATE);
    // Both rungs: never run, so both score "—" rather than 0.00.
    expect(screen.getAllByText("never run")).toHaveLength(2);
    expect(screen.getAllByText("—")).toHaveLength(2);
  });

  it("surfaces the harness code behind a voided gate run", () => {
    renderPanel(artifactsOf(CODEX), evidenceFor("apex-agents/world425-jrf-01"));
    expect(screen.getByText("reward file missing")).toBeInTheDocument();
  });

  it("names ge/nop-positive as the blocker it is", () => {
    renderPanel(artifactsOf(CODEX), evidenceFor("ge/nop-positive"));
    expect(screen.getByText("nop positive")).toBeInTheDocument();
    // Said twice on purpose: once as the rung's note, once as the gate's
    // overall reading. Both are the right place for it.
    expect(screen.getAllByText(/measures nothing/).length).toBeGreaterThanOrEqual(1);
  });

  it("can be hidden when the gate is shown elsewhere on screen", () => {
    renderPanel(artifactsOf(CODEX), evidenceFor("ge/gate-probe"), { showGate: false });
    expect(screen.queryByText("validity gate")).not.toBeInTheDocument();
  });
});

import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import type { GateResult, RealTrialRecord, VerifierArtifacts } from "@/contracts";
import claudeCodeSample from "@/data/real/sample-claude-code.json";
import codexSample from "@/data/real/sample-codex.json";

import type { ModuleCapabilities } from "../types";
import VerifierPanel from "./module";
import { verifierPanelConfigSchema, type VerifierPanelConfig } from "./manifest";

const CODEX = codexSample as unknown as RealTrialRecord;
const CLAUDE = claudeCodeSample as unknown as RealTrialRecord;

const CAPS: ModuleCapabilities = { canWrite: false, canReview: false, isAdmin: false, isOwner: false };

function artifactsOf(record: RealTrialRecord): VerifierArtifacts {
  return {
    trialId: record.id,
    reward: record.reward,
    rewardDetails: record.rewardDetails,
    exceptionType: record.exceptionType,
  };
}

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

it("renders reported dimensions without inventing an aggregate or criteria", () => {
  renderPanel({
    trialId: "dimensions-only", reward: { controls: 1, counterexample: 0.75 },
    rewardDetails: null, exceptionType: null,
  }, null);
  expect(screen.getByText("counterexample")).toBeInTheDocument();
  expect(screen.getByText("0.75")).toBeInTheDocument();
  expect(screen.getByLabelText("trial reward")).toHaveTextContent("—");
});

// Stored rewards of production trial 9b9bf1e3 (editorial-skills, an execution_integrity launch), trimmed.
const INTEGRITY_REWARD = {
  reward: 1, continue: 0, output_integrity: 1,
  "context/reward": 0, "context/continue": 1, "proof-resolution/reward": 1,
};

it("heads an execution-integrity trial as a check, not an overall score", () => {
  renderPanel({
    trialId: "integrity", reward: INTEGRITY_REWARD, rewardDetails: null,
    exceptionType: null, machineResultRole: "execution_integrity", reviewEnabled: true,
  }, null);
  expect(screen.getByLabelText("trial reward")).toHaveTextContent("passed");
  expect(screen.getByText("Execution integrity")).toBeInTheDocument();
  expect(screen.getByText(/People rank this output under Human preference/)).toBeInTheDocument();
  expect(screen.queryByText("Overall score")).toBeNull();
  expect(screen.getByText("output_integrity")).toBeInTheDocument();
});

it("does not point an integrity trial no round can show at a Human preference section", () => {
  // Production trial 508ca2f3: its run read `review_enabled: false` after preparation
  // recorded `invalid_completion`; its stored rewards, trimmed.
  renderPanel({
    trialId: "integrity-closed", rewardDetails: null, exceptionType: null,
    reward: { reward: 0, continue: 0, output_integrity: 0, "context/reward": 0, "context/continue": 1 },
    machineResultRole: "execution_integrity", reviewEnabled: false,
  }, null);
  expect(screen.getByLabelText("trial reward")).toHaveTextContent("failed");
  expect(screen.getByText("Execution integrity")).toBeInTheDocument();
  expect(screen.getByText(/No review round shows this output/)).toBeInTheDocument();
  expect(screen.queryByText(/People rank this output under Human preference/)).toBeNull();
});

it("keeps a task-score trial's number, whatever its dimensions are named", () => {
  renderPanel({
    trialId: "task-score", reward: { reward: 1 }, rewardDetails: null,
    exceptionType: null, machineResultRole: "task_score",
  }, null);
  expect(screen.getByLabelText("trial reward")).toHaveTextContent("1.00");
  expect(screen.getByText("Scored")).toBeInTheDocument();
  expect(screen.getByText("Overall score")).toBeInTheDocument();
});

it("calls a trial scored without details graded, and says only what is missing", () => {
  // Stored with a score and no criteria: a Docker-lane PinchBench trial (e3e9887a).
  renderPanel({
    trialId: "score-only", reward: { reward: 0.9 },
    rewardDetails: null, exceptionType: null,
  }, null);
  expect(screen.getByLabelText("trial reward")).toHaveTextContent("0.90");
  expect(screen.queryByText(/awaiting a graded trial/)).toBeNull();
  expect(screen.queryByText(/nothing to explain it/)).toBeNull();
  expect(screen.getByText("Scored")).toBeInTheDocument();
  expect(screen.queryByText(/awaiting per-criterion details/)).not.toBeInTheDocument();
  expect(
    screen.getByText(/overall score without separate criterion results/),
  ).toBeInTheDocument();
  expect(screen.getByText(/files the grader wrote are in the run folder/)).toBeInTheDocument();
});

it("never calls a trial the verifier did not judge partly measured", () => {
  // As ingest labels an unjudged zero: one reward, `no_answer`, no criteria.
  renderPanel({
    trialId: "no-answer-only", reward: { reward: 0 }, rewardDetails: null,
    exceptionType: null, scoreReason: "no_answer",
  }, null);
  expect(screen.getByLabelText("trial reward")).toHaveTextContent("not graded");
  expect(screen.queryByText(/reward\.json · one score/)).toBeNull();
  expect(screen.queryByText(/awaiting per-criterion details/)).toBeNull();
  expect(screen.queryByText(/recorded for this score/)).toBeNull();
  expect(screen.getByText("Not graded")).toBeInTheDocument();
  expect(screen.getByText("No agent output was available to judge.")).toBeInTheDocument();
});

it("shows a no-answer after agent output as a counted 0", () => {
  // The API marks it: the agent produced output tokens but wrote no answer.
  renderPanel({
    trialId: "worked-no-answer", reward: { reward: 0 }, rewardDetails: null,
    exceptionType: null, scoreReason: "no_answer", noAnswerCounts: true,
  }, null);
  expect(screen.getByLabelText("trial reward")).toHaveTextContent("0.00");
  expect(screen.getByText("Scored 0 · no answer")).toBeInTheDocument();
  expect(screen.getByText("The agent worked but wrote no final answer, so it scores 0.")).toBeInTheDocument();
  expect(screen.queryByText("Not graded")).toBeNull();
});

it("shows a refusal as a scored 0 named for its reason", () => {
  // As ingest labels Harbor's 0 for a refusal: one reward, no details, `refusal`.
  renderPanel({
    trialId: "refused", reward: { reward: 0 }, rewardDetails: null,
    exceptionType: null, scoreReason: "refusal",
  }, null);
  expect(screen.getByLabelText("trial reward")).toHaveTextContent("0.00");
  expect(screen.getByText("Scored 0 · refusal")).toBeInTheDocument();
  expect(screen.queryByText("Not graded")).toBeNull();
});

it("keeps an execution-integrity refusal headed as integrity", () => {
  // Review (headless): the header chip names the refusal; the panel keeps the launch's role.
  renderPanel({
    trialId: "integrity-refused", reward: { reward: 0 }, rewardDetails: null,
    exceptionType: null, scoreReason: "refusal",
    machineResultRole: "execution_integrity", reviewEnabled: true,
  }, null);
  expect(screen.getByText("Execution integrity")).toBeInTheDocument();
  expect(screen.queryByText("Scored 0 · refusal")).toBeNull();
});

it("reports no score when nothing was scored", () => {
  renderPanel({
    trialId: "ungraded", reward: null, rewardDetails: null, exceptionType: null,
  }, null);
  expect(screen.getByText("No score recorded")).toBeInTheDocument();
});

it("shows a reward-only mean score independently of the aggregate", () => {
  renderPanel({
    trialId: "mean-only", reward: { reward: 0.25, mean_score: 0.75 },
    rewardDetails: null, exceptionType: null,
  }, null);
  const reported = screen.getByLabelText("Reported Harbor reward dimensions");
  expect(within(reported).getByText("mean_score")).toBeInTheDocument();
  expect(within(reported).getByText("0.75")).toBeInTheDocument();
  expect(screen.getByLabelText("trial reward")).toHaveTextContent("0.25");
});

function renderPanel(
  verifier: VerifierArtifacts,
  validityGate: GateResult | null,
  overrides: Partial<VerifierPanelConfig> = {},
  runGate: () => Promise<void> = () => Promise.resolve(),
) {
  return render(
    <VerifierPanel
      instanceId="vp"
      config={verifierPanelConfigSchema.parse(overrides) as VerifierPanelConfig}
      data={{ verifier, validityGate }}
      actions={{ "task.runGate": runGate }}
      capabilities={CAPS}
    />,
  );
}

it("keeps reward-only dimensions beside partial criteria without duplicating detailed scores", () => {
  renderPanel({
    trialId: "partial-details", reward: { reward: 0.25, controls: 1, counterexample: 0.75 },
    rewardDetails: { controls: { score: 1, criteria: [{ id: "c", name: "explained control", value: 1, weight: 1 }] } },
    exceptionType: null,
  }, null);
  const reported = screen.getByLabelText("Reported Harbor reward dimensions");
  expect(within(reported).getByText("counterexample")).toBeInTheDocument();
  expect(within(reported).getByText("0.75")).toBeInTheDocument();
  expect(within(reported).queryByText("controls")).not.toBeInTheDocument();
  expect(screen.getByText("explained control")).toBeInTheDocument();
  expect(screen.getByLabelText("trial reward")).toHaveTextContent("0.25");
});

const NO_GATE = null;

it.each([
  ["automated", "Automated checks"],
  ["llm_judge", "LLM judge"],
  ["hybrid", "Automated checks + LLM judge"],
])("shows the task's declared %s grading method", (gradingType, label) => {
  renderPanel({ trialId: "declared", reward: { reward: 0.12 }, rewardDetails: null, exceptionType: null, gradingType }, null);
  expect(screen.getByText(label)).toBeInTheDocument();
  expect(screen.getByText(label)).toHaveAttribute("title", "Grading method declared in the task's metadata; not a record of which checks ran.");
});

describe("the headline score", () => {
  it.each([0, 0.12, 1])("treats a scalar reward of %s as scored without requiring criterion details or a gate", (reward) => {
    renderPanel({ trialId: "scalar", reward: { reward }, rewardDetails: null, exceptionType: null }, NO_GATE);
    expect(screen.getByText("Scored")).toBeInTheDocument();
    expect(screen.getByLabelText("trial reward")).toHaveTextContent(reward.toFixed(2));
    expect(screen.queryByText(/awaiting|not measured|nothing to explain/)).not.toBeInTheDocument();
    expect(screen.getByText("The verifier reported an overall score without separate criterion results.")).toBeInTheDocument();
  });

  it("does not describe absent results as scalar-only grades", () => {
    renderPanel({ trialId: "pending", reward: null, rewardDetails: null, exceptionType: null }, NO_GATE);
    expect(screen.getByText("No score recorded")).toBeInTheDocument();
    expect(screen.queryByText("Scored")).not.toBeInTheDocument();
    expect(screen.queryByText(/overall score without/)).not.toBeInTheDocument();
  });

  it("shows the real aggregate for a passing run", () => {
    renderPanel(artifactsOf(CODEX), NO_GATE);
    expect(screen.getByLabelText("trial reward")).toHaveTextContent("1.00");
  });

  it.each(["legacy-note", "structured"])("labels a %s no-answer attempt as not graded", (source) => {
    renderPanel({
      trialId: "no-answer", reward: { reward: 0, mean_score: 0 }, exceptionType: null,
      scoreReason: source === "structured" ? "no_answer" : null,
      rewardDetails: source === "legacy-note" ? {
        mean_score: { score: 0, criteria: [], note: "no agent output; judge not invoked" },
      } : null,
    }, NO_GATE);
    expect(screen.getByLabelText("trial reward")).toHaveTextContent("not graded");
    expect(screen.queryByText("Scored")).not.toBeInTheDocument();
  });

  it.each([null, "no_answer"] as const)("preserves mixed grades with score reason %s", (scoreReason) => {
    renderPanel({
      trialId: "mixed", reward: { reward: 0.5 }, exceptionType: null, scoreReason,
      rewardDetails: {
        empty: { score: 0, criteria: [], note: "judge not invoked" },
        graded: { score: 1, criteria: [{ id: "c", name: "c", value: 1, weight: 1 }] },
      },
    }, NO_GATE);
    expect(screen.getByLabelText("trial reward")).toHaveTextContent("0.50");
  });

  it("keeps a fractional dimension score distinct from a zero aggregate", () => {
    // Real claude-code output on this task: mean_score 0.857, reward 0.0.
    // Showing only one of the two would erase the fact that most criteria
    // passed and the aggregation still failed the run.
    renderPanel(artifactsOf(CLAUDE), NO_GATE);
    expect(screen.getByText("0.00")).toBeInTheDocument();
    expect(screen.getByText("0.86")).toBeInTheDocument();
  });

  it.each(["legacy-note", "structured"])("keeps a void trial's dash despite %s no-answer evidence", (source) => {
    renderPanel({
      trialId: "void-no-answer", reward: null, exceptionType: "RewardFileNotFoundError",
      scoreReason: source === "structured" ? "no_answer" : null,
      rewardDetails: source === "legacy-note" ? {
        mean_score: { score: 0, criteria: [], note: "judge not invoked" },
      } : null,
    }, NO_GATE);
    expect(screen.getByLabelText("trial reward")).toHaveTextContent("—");
    expect(screen.getByText(/Excluded from metrics/)).toBeInTheDocument();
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

describe("a void trial", () => {
  const TIMED_OUT = { trialId: "void", reward: null, rewardDetails: null, exceptionType: "AgentTimeoutError" };

  it("shows the recorded reason and claims nothing about a reward file", () => {
    const failureReason = "grader did not score; its last output: reward: 0.84";
    const { container } = renderPanel({ ...TIMED_OUT, failureReason }, NO_GATE);
    expect(screen.getByText(failureReason)).toBeInTheDocument();
    expect(container).toHaveTextContent("void — AgentTimeoutError");
    expect(container).not.toHaveTextContent(/reward file|§/);
  });

  it("adds no reason when none is recorded", () => {
    const { container } = renderPanel({ ...TIMED_OUT, failureReason: null }, NO_GATE);
    expect(container).not.toHaveTextContent(/reward file|§/);
    expect(screen.getByText(/Excluded from metrics/)).toBeInTheDocument();
  });

  it.each([undefined, "no_answer"] as const)("calls a failed attempt that names no exception void (%s)", (scoreReason) => {
    const attemptFailure = { phase: "agent", code: "agent_environment_error", message: null, retryable: true } as const;
    const failureReason = "step solve: AgentTimeoutError";
    const { container } = renderPanel(
      { ...TIMED_OUT, exceptionType: null, attemptFailure, scoreReason, failureReason }, NO_GATE);
    expect(screen.getByText("No score")).toBeInTheDocument();
    expect(screen.getByLabelText("trial reward")).toHaveTextContent("—");
    expect(container).toHaveTextContent("void — agent_environment_error");
    expect(screen.getByText(failureReason)).toBeInTheDocument();
  });

  it("shows the same run as scored once its grade is counted", () => {
    const { container } = renderPanel(
      { ...TIMED_OUT, reward: { reward: 0.84, pongs: 0.8, startup: 1 }, failureReason: null }, NO_GATE);
    expect(screen.getByText("Scored")).toBeInTheDocument();
    expect(screen.getByLabelText("trial reward")).toHaveTextContent("0.84");
    expect(container).not.toHaveTextContent(/void|Excluded from metrics/);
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
    renderPanel(artifactsOf(CODEX), PASS_GATE);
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
    renderPanel(artifactsOf(CODEX), {
      ...PASS_GATE,
      outcome: "void",
      passed: false,
      oracleReward: null,
      oracleExceptions: 1,
      gateError: "reward_file_missing",
    });
    expect(screen.getByText("reward file missing")).toBeInTheDocument();
    const oracle = screen.getByText(/oracle — run solution/).closest("li");
    expect(oracle).toHaveTextContent("—");
    expect(oracle).not.toHaveTextContent("0.00");
  });

  it("names ge/nop-positive as the blocker it is", () => {
    renderPanel(artifactsOf(CODEX), {
      ...PASS_GATE,
      outcome: "nop_positive",
      passed: false,
      nopReward: 1,
    });
    expect(screen.getByText("nop positive")).toBeInTheDocument();
    // Said twice on purpose: once as the rung's note, once as the gate's
    // overall reading. Both are the right place for it.
    expect(screen.getAllByText(/measures nothing/).length).toBeGreaterThanOrEqual(1);
  });

  it("hides the gate button when the host supplies no task.runGate action or blocks writes", async () => {
    const { ModuleHost } = await import("../host");
    const { diagnosticsLayout } = await import("@/data/layouts");
    const resources = {
      verifier: artifactsOf(CODEX),
      validityGate: {
        ...PASS_GATE,
        outcome: "not_run" as const,
        passed: false,
        nopReward: null,
        oracleReward: null,
      },
    };
    const { unmount } = render(
      <ModuleHost
        layout={diagnosticsLayout}
        slot="diagnostics"
        resources={resources}
        actions={{}}
        capabilities={{ canWrite: true, canReview: false, isAdmin: false, isOwner: false }}
      />,
    );
    expect(await screen.findByText("validity gate")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Run gate/ })).not.toBeInTheDocument();
    unmount();

    const runGate = vi.fn(() => Promise.resolve());
    render(
      <ModuleHost
        layout={diagnosticsLayout}
        slot="diagnostics"
        resources={resources}
        actions={{ "task.runGate": runGate }}
        capabilities={CAPS}
      />,
    );
    expect(await screen.findByText("validity gate")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Run gate/ })).not.toBeInTheDocument();
    expect(runGate).not.toHaveBeenCalled();
  });

  it("offers the gate run exactly while nothing has run", async () => {
    // Principal ruling (2026-08-26): nop/oracle are first-run options — a
    // recorded gate makes rerunning them pointless, so the button yields.
    const runGate = vi.fn(() => Promise.resolve());
    renderPanel(
      artifactsOf(CODEX),
      {
        ...PASS_GATE,
        outcome: "not_run",
        passed: false,
        nopReward: null,
        oracleReward: null,
      },
      {},
      runGate,
    );
    const button = screen.getByRole("button", { name: /Run gate/ });
    await userEvent.click(button);
    expect(runGate).toHaveBeenCalledTimes(1);
  });

  it("shows no gate button once the gate has run", () => {
    renderPanel(artifactsOf(CODEX), PASS_GATE);
    expect(
      screen.queryByRole("button", { name: /Run gate/ }),
    ).not.toBeInTheDocument();
  });

  it("can be hidden when the gate is shown elsewhere on screen", () => {
    renderPanel(artifactsOf(CODEX), PASS_GATE, { showGate: false });
    expect(screen.queryByText("validity gate")).not.toBeInTheDocument();
  });
});

describe("task-specific reward details (419)", () => {
  // Verbatim `verifier/reward-details.json` from trial
  // bcf357a9-90a5-472d-acae-66754aeb168f: crashed `Dimension` in production
  // (`Cannot read properties of undefined (reading 'toFixed')`).
  const PI_REWARD_DETAILS = {
    session_id: "MSC-1789579200-796098",
    role_id: "S08",
    employee_id: "MSC-ID-SPC-001",
    episode_score: 0.36,
    mcq_score: 0.98,
    clinical_ops_score: 0.17,
    clinical_ops_breakdown: {
      treatment_accuracy: 0.1,
      investigation_quality: 0.54,
      triage_quality: 0.15,
    },
    director_rating: 0.0,
    total_steps: 83,
    summary:
      "Session:      MSC-1789579200-796098\nRole:         Infectious Disease Physician (S08)\nEmployee:     MSC-ID-SPC-001\nTotal steps:  83\n",
    case_outcomes: [
      {
        patient_id: "PT_0079",
        process_label: "EXPEDITED",
        difficulty: "medium",
        score: 0.1,
        steps_used: 20,
        steps_budget: 29,
        mandatory_complete: false,
        tools_used: 13,
      },
    ],
  };

  it("renders without crashing and shows the fallback text instead of dimensions", () => {
    expect(() =>
      renderPanel(
        {
          trialId: "pi-raw-floor",
          reward: { reward: 0.36 },
          exceptionType: null,
          rewardDetails: PI_REWARD_DETAILS as unknown as VerifierArtifacts["rewardDetails"],
        },
        NO_GATE,
      ),
    ).not.toThrow();
    expect(screen.getByLabelText("trial reward")).toHaveTextContent("0.36");
    expect(
      screen.getByText("task-specific reward details (download reward-details.json)"),
    ).toBeInTheDocument();
  });

  it("counts task-specific details as measured evidence, not an awaited grade (Codex P2, PR 415 r4)", () => {
    renderPanel(
      {
        trialId: "pi-raw-floor",
        reward: { reward: 0.36 },
        exceptionType: null,
        rewardDetails: PI_REWARD_DETAILS as unknown as VerifierArtifacts["rewardDetails"],
      },
      NO_GATE,
    );
    expect(screen.queryByText(/awaiting a graded trial/)).toBeNull();
    expect(screen.getByText(/reward-details\.json · task-specific report/)).toBeInTheDocument();
  });
});

it("shows evidence read failures without claiming explanations were not recorded", () => {
  renderPanel({ trialId: "failed-read", reward: { reward: 1 }, rewardDetails: null, exceptionType: null,
    detailsError: "Grading details could not be loaded. Refresh to retry." }, null);
  expect(screen.getByRole("alert")).toHaveTextContent("could not be loaded");
  expect(screen.getByLabelText("trial reward")).toHaveTextContent("1.00");
  expect(screen.queryByText(/without separate criterion results/)).toBeNull();
});


it.each([true, false])("shows retained evidence validation warning only when invalid=%s", (evidenceInvalid) => {
  renderPanel({ ...artifactsOf(CODEX), evidenceInvalid }, null);
  const warning = screen.queryByText(/This trial’s evidence validation failed/);
  if (evidenceInvalid) expect(warning).toBeVisible();
  else expect(warning).not.toBeInTheDocument();
  expect(screen.getByLabelText("trial reward")).toBeVisible();
});


it("preserves a recorded dimension whose name collides with a criterion ID", () => {
  renderPanel({
    trialId: "dimension-collision", reward: { reward: 1, "research/reward": 0.25 }, exceptionType: null,
    rewardDetails: { reward: { score: 1, criteria: [{ id: "research/reward", name: "Root criterion", value: 1, weight: 1 }] } },
  }, null);
  const dimensions = screen.getByLabelText("Reported Harbor reward dimensions");
  expect(within(dimensions).getByText("research/reward")).toBeVisible();
  expect(within(dimensions).getByText("0.25")).toBeVisible();
});

import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { GateEvidence, RealTrialRecord, TaskTrials } from "@/contracts";
import claudeCodeSample from "@/data/real/sample-claude-code.json";
import codexSample from "@/data/real/sample-codex.json";
import gates from "@/data/real/gates.json";

import type { ModuleCapabilities } from "../types";
import HintLadder from "./module";
import { hintLadderConfigSchema, type HintLadderConfig } from "./manifest";

const CODEX = codexSample as unknown as RealTrialRecord;
const CLAUDE = claudeCodeSample as unknown as RealTrialRecord;
const TASK = CODEX.taskName as string;

const CAPS: ModuleCapabilities = { canWrite: false, canReview: false, isAdmin: false };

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

function evidenceFor(taskName: string): GateEvidence {
  const task = gates.tasks.find((t) => t.taskName === taskName);
  return { taskName, runs: (task?.runs ?? []) as GateEvidence["runs"] };
}

function renderLadder(
  taskTrials: TaskTrials,
  gateEvidence: GateEvidence,
  overrides: Partial<HintLadderConfig> = {},
) {
  return render(
    <HintLadder
      instanceId="hl"
      config={hintLadderConfigSchema.parse(overrides) as HintLadderConfig}
      data={{ taskTrials, gateEvidence }}
      actions={{}}
      capabilities={CAPS}
    />,
  );
}

describe("the ladder", () => {
  it("renders all five rungs with the oracle first", () => {
    renderLadder(REAL_PAIR, evidenceFor(TASK));
    const rungs = screen.getAllByRole("listitem");
    expect(rungs).toHaveLength(5);
    expect(rungs[0]).toHaveTextContent("Oracle");
    expect(rungs[1]).toHaveTextContent("L0 — none");
    expect(rungs[4]).toHaveTextContent("L3 — maximal");
  });

  it("fills L0 from the task's ordinary trials, which are unhinted by definition", () => {
    renderLadder(REAL_PAIR, evidenceFor(TASK));
    const l0 = screen.getAllByRole("listitem")[1];
    // The real pair: codex 1.00, claude-code 0.00 aggregate.
    expect(l0).toHaveTextContent("codex 1.00");
    expect(l0).toHaveTextContent("claude-code 0.00");
  });

  it("marks every rung with no evidence as not run, rather than drawing an imagined curve", () => {
    // This task has trials but no nop/oracle gate run, so four of five rungs
    // are genuinely unmeasured: the oracle plus L1–L3. Only L0 has data.
    renderLadder(REAL_PAIR, evidenceFor(TASK));
    expect(screen.getAllByText("not run")).toHaveLength(4);
  });

  it("withholds a shape and says why when no sweep has been run", () => {
    renderLadder(REAL_PAIR, evidenceFor(TASK));
    expect(screen.getByText("insufficient data")).toBeInTheDocument();
    expect(screen.getByText("pending")).toBeInTheDocument();
  });

  it("flags L0 as below the statistical floor at n=2", () => {
    // SPEC §8.4e sets n ≥ 3 as a hard requirement. Two agents is not a curve.
    renderLadder(REAL_PAIR, evidenceFor(TASK));
    expect(screen.getByText("below n≥3")).toBeInTheDocument();
  });
});

describe("real oracle evidence", () => {
  it("shows a passing oracle rung when the task has one", () => {
    renderLadder(
      { taskName: "apex-agents/world425-jcf-01", trials: [] },
      evidenceFor("apex-agents/world425-jcf-01"),
    );
    const oracle = screen.getAllByRole("listitem")[0];
    expect(oracle).toHaveTextContent("1.00");
    expect(oracle).toHaveTextContent("oracle 1.00");
  });

  it("shows a voided oracle run as void, not as a zero", () => {
    renderLadder(
      { taskName: "apex-agents/world246-es-02", trials: [] },
      evidenceFor("apex-agents/world246-es-02"),
    );
    const oracle = screen.getAllByRole("listitem")[0];
    expect(oracle).toHaveTextContent("oracle void");
    // …and the void is excluded from the mean, which stays 1.00.
    expect(oracle).toHaveTextContent("1.00");
    expect(oracle).toHaveTextContent("1 void");
  });

  it("blocks on an oracle below 1.0, whatever L0 did", () => {
    renderLadder(
      { taskName: "t", trials: [] },
      { taskName: "t", runs: [{ rung: "oracle", reward: 0.5, exceptionType: null, startedAt: "x", finishedAt: null }] },
    );
    expect(screen.getByText("oracle below one")).toBeInTheDocument();
    expect(screen.getByText("blocker")).toBeInTheDocument();
  });
});

describe("the recorded scalars and provenance", () => {
  it("reports rung-at-first-pass and L2 variance", () => {
    renderLadder(REAL_PAIR, evidenceFor("apex-agents/world425-jcf-01"));
    expect(screen.getByText("rung at first pass")).toBeInTheDocument();
    expect(screen.getByText("cross-agent variance @ L2")).toBeInTheDocument();
  });

  it("can hide the scalars", () => {
    renderLadder(REAL_PAIR, evidenceFor(TASK), { showScalars: false });
    expect(screen.queryByText("rung at first pass")).not.toBeInTheDocument();
  });

  it("states the provenance disclaimer the spec requires", () => {
    // SPEC §8.4e: "Do not attribute this to Tencent anywhere."
    renderLadder(REAL_PAIR, evidenceFor(TASK));
    // Matched on a contiguous fragment: the sentence emphasises "not" in its
    // own element, so a regex spanning it finds nothing.
    expect(screen.getByText(/a Tencent methodology/i)).toBeInTheDocument();
  });

  it("renders an empty task without throwing", () => {
    renderLadder({ taskName: "t", trials: [] }, { taskName: "t", runs: [] });
    expect(screen.getByText("insufficient data")).toBeInTheDocument();
    expect(screen.getAllByText("not run")).toHaveLength(5);
  });
});

describe("provenance is stated, not implied", () => {
  it("names what is measured and what input is missing", () => {
    renderLadder(REAL_PAIR, evidenceFor("apex-agents/world425-jcf-01"));
    expect(screen.getByText("partly measured")).toBeInTheDocument();
    expect(screen.getByText(/oracle, L0 from real trials/)).toBeInTheDocument();
    expect(screen.getByText(/awaiting a hint sweep for L1, L2, L3/)).toBeInTheDocument();
  });

  it("says nothing is measured when no rung has data", () => {
    renderLadder({ taskName: "t", trials: [] }, { taskName: "t", runs: [] });
    expect(screen.getByText("not measured")).toBeInTheDocument();
    expect(screen.getByText(/awaiting a hint sweep for oracle, L0, L1, L2, L3/)).toBeInTheDocument();
  });
})

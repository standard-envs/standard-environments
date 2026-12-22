import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { CriteriaSet, GradeReport } from "@/contracts";

import type { ModuleCapabilities } from "../types";
import { gradePanelConfigSchema } from "./manifest";
import GradePanel from "./module";

const CAPS: ModuleCapabilities = { canWrite: false, canReview: false, isAdmin: false, isOwner: false };
const CRITERIA: CriteriaSet = { aggregation: "weighted_mean", criteria: [] };

function renderGrade(grade: GradeReport) {
  return render(
    <GradePanel
      instanceId="grade"
      config={gradePanelConfigSchema.parse({ animateScore: false, collapsePassing: false })}
      data={{ grade, criteria: CRITERIA }}
      actions={{ "grade.setGroundTruth": vi.fn(async () => {}) }}
      capabilities={CAPS}
    />,
  );
}

describe("authoritative score evidence", () => {
  it("keeps the threshold reward distinct from the judged mean and explains it", () => {
    renderGrade({
      trialId: "trial",
      aggregation: "reported",
      total: 0.125,
      reportedReward: 0,
      meanScore: 0.125,
      entries: [
        {
          dimension: "mean_score",
          criterionId: "ver_grounded",
          criterionName: "states_the_governing_rule",
          score: 1,
          weight: 2,
          status: "scored",
          description: "State the governing rule",
          note: "The answer cites the controlling rule.",
        },
      ],
    });

    expect(screen.getByText("reward 0.00")).toBeInTheDocument();
    expect(screen.getByText("mean score 0.13")).toBeInTheDocument();
    expect(screen.getByText("states_the_governing_rule")).toBeInTheDocument();
    expect(screen.getByText("The answer cites the controlling rule.")).toBeInTheDocument();
  });
});

it("keeps reported scores and wording when a repeated id has no unique match", () => {
  const criteria: CriteriaSet = {
    aggregation: "reported",
    criteria: ["alpha", "beta", "gamma"].map((name) => ({
      id: "shared", kind: "judge", fn: "rk.llm_judge", statement: name, config: {},
      path: `tests/${name === "gamma" ? "b" : "a"}/${name}.toml`,
      dimension: name === "gamma" ? "b" : "a", weight: 1, editable: false,
    })),
  };
  const entry = { criterionId: "shared", weight: 1, status: "scored" as const };
  const grade: GradeReport = {
    trialId: "trial", aggregation: "reported", reportedReward: 0.25, total: 0.25, meanScore: null,
    entries: [
      { ...entry, dimension: "a", score: 0, description: "Recorded wording" },
      { ...entry, dimension: "b", score: 1 },
      { ...entry, dimension: "unmatched", score: 0.5 },
    ],
  };
  render(<GradePanel instanceId="shared"
    config={gradePanelConfigSchema.parse({ animateScore: false, collapsePassing: false, showGroundTruth: true })}
    data={{ grade, criteria }} actions={{ "grade.setGroundTruth": vi.fn() }}
    capabilities={{ ...CAPS, canReview: true }} />);
  expect(screen.getByText("reward 0.25")).toBeVisible();
  expect(screen.getByText("Recorded wording")).toBeVisible();
  expect(screen.getByText("gamma")).toBeVisible();
  expect(screen.getByText("0.5")).toBeVisible();
  expect(screen.queryByText(/alpha|beta|different bundle|ground truth/)).toBeNull();
});

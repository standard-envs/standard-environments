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

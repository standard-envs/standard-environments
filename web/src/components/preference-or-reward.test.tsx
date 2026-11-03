import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { humanPreferenceFromWire } from "@/lib/human-preference";

import { PreferenceOrReward } from "./preference-or-reward";

const TRIAL = "9b9bf1e3-0a41-4024-8a9a-c4f31aa1fa89";

/** A reward cell as the runs, benchmark and task tables render it. */
function cell(wire: Parameters<typeof humanPreferenceFromWire>[0], trialId: string | null = TRIAL) {
  return render(
    <PreferenceOrReward preference={humanPreferenceFromWire(wire)} trialId={trialId}>1.00</PreferenceOrReward>,
  );
}

describe("a run's reward cell", () => {
  it("reads an execution-integrity run's saved preference, linked to its decisions", () => {
    // RunRead.human_preference of editorial-skills' favorite run after the 2026-11-02 decision.
    cell({ machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 1, decided_count: 1 });
    const link = screen.getByRole("link", { name: "Preferred 1 of 1" });
    expect(link).toHaveAttribute("href", `/trials/${TRIAL}#human-preference`);
    // Neutral, so a cell coloured by the integrity check does not tint the preference.
    expect(link).toHaveClass("text-text");
    expect(screen.queryByText("1.00")).toBeNull();
  });

  it("says the review is still to come before any decision is saved", () => {
    cell({ machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 0, decided_count: 0 });
    expect(screen.getByRole("link", { name: "Awaiting review" })).toBeInTheDocument();
  });

  it("keeps the grader's result when the launch opted out of review", () => {
    // `human_review_enabled = false` keeps the role and prepares no round (Codex, PR 1424).
    cell({ machine_result_role: "execution_integrity", review_enabled: false, preferred_count: 0, decided_count: 0 });
    expect(screen.getByText("1.00")).toBeInTheDocument();
    expect(screen.queryByText("Awaiting review")).toBeNull();
  });

  it("keeps the score of a task-score run and of a run no group launched", () => {
    cell({ machine_result_role: "task_score", review_enabled: true, preferred_count: 0, decided_count: 1 });
    expect(screen.getByText("1.00")).toBeInTheDocument();
    cell(null);
    expect(screen.getAllByText("1.00")).toHaveLength(2);
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("still names the preference when the run lists no trial to link", () => {
    cell({ machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 0, decided_count: 2 }, null);
    expect(screen.getByText("Preferred 0 of 2")).toBeInTheDocument();
    expect(screen.queryByRole("link")).toBeNull();
  });
});

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { humanPreferenceFromWire } from "@/lib/human-preference";

import { PreferenceOrReward } from "./preference-or-reward";

const TRIAL = "9b9bf1e3-0a41-4024-8a9a-c4f31aa1fa89";

type Wire = Omit<NonNullable<Parameters<typeof humanPreferenceFromWire>[0]>, "leading"> & { leading?: boolean };

/** A reward cell as the runs, benchmark and task tables render it; a lone reviewer's pick
 *  leads, as `run_preferences` writes it, unless *wire* says otherwise. */
function cell(wire: Wire | null, trialId: string | null = TRIAL, reward: number | null = 1, votes?: { shown: boolean; onToggle: () => void }) {
  const read = wire ? { leading: wire.preferred_count > 0, ...wire } : null;
  return render(
    <PreferenceOrReward preference={humanPreferenceFromWire(read)} trialId={trialId} reward={reward} votes={votes}>
      {reward === null ? "—" : reward.toFixed(2)}
    </PreferenceOrReward>,
  );
}

describe("a run's reward cell", () => {
  it("reads an execution-integrity run's saved preference, linked to its decisions", () => {
    // `RunRead.human_preference` as `run_preferences` writes it for a favorite run.
    cell({ machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 1, decided_count: 1 });
    const link = screen.getByRole("link", { name: "Preferred 1 of 1 · Leading" });
    expect(link).toHaveAttribute("href", `/trials/${TRIAL}#human-preference`);
    // Neutral, so a cell coloured by the integrity check does not tint the preference.
    expect(link).toHaveClass("text-text");
    expect(screen.queryByText("1.00")).toBeNull();
  });

  it("says the review is still to come before any decision is saved", () => {
    cell({ machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 0, decided_count: 0 });
    expect(screen.getByRole("link", { name: "Awaiting review" })).toBeInTheDocument();
  });

  it("names the grader's integrity result when the launch opted out of review", () => {
    // `human_review_enabled = false` keeps the role and prepares no round.
    cell({ machine_result_role: "execution_integrity", review_enabled: false, preferred_count: 0, decided_count: 0 });
    expect(screen.getByText("Integrity passed")).toBeInTheDocument();
    expect(screen.queryByText("1.00")).toBeNull();
    expect(screen.queryByText("Awaiting review")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("names a failed integrity check, not a score, when no round can show the run", () => {
    // Production run 508ca2f3: preparation recorded `invalid_completion`, so the read
    // closes it (`review_enabled: false`) with a 0 integrity reward.
    cell({ machine_result_role: "execution_integrity", review_enabled: false, preferred_count: 0, decided_count: 0 }, TRIAL, 0);
    expect(screen.getByText("Integrity failed")).toBeInTheDocument();
    expect(screen.queryByText("0.00")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("keeps an ungraded integrity run's placeholder when no round can show it", () => {
    cell({ machine_result_role: "execution_integrity", review_enabled: false, preferred_count: 0, decided_count: 0 }, TRIAL, null);
    expect(screen.getByText("—")).toBeInTheDocument();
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

  it("opens a voted run's votes from a table that passes them, without opening its row", () => {
    // The production codex row: dev-admin's one vote went to another output.
    const onToggle = vi.fn();
    const onRow = vi.fn();
    const preference = humanPreferenceFromWire({ machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 0, decided_count: 1, leading: false });
    render(<div onClick={onRow}><PreferenceOrReward preference={preference} trialId={TRIAL} reward={1} votes={{ shown: false, onToggle }}>1.00</PreferenceOrReward></div>);
    const toggle = screen.getByRole("button", { name: "Preferred 0 of 1: show votes" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(onToggle).toHaveBeenCalledOnce();
    expect(onRow).not.toHaveBeenCalled();
  });

  it("keeps the trial link while no decision is saved, as there are no votes to open", () => {
    cell({ machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 0, decided_count: 0 }, TRIAL, 1, { shown: false, onToggle: vi.fn() });
    expect(screen.getByRole("link", { name: "Awaiting review" })).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });
});

import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { CampaignTask } from "@/data/campaigns-client";
import { campaignStanding } from "@/lib/campaign-standing";

import { CampaignLiveFeed } from "./live-feed";
import { CampaignStandings } from "./standings";
import { CampaignTaskGrid, sameTile } from "./task-grid";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

/** A finished tile retaining its raw technical reward and original trial link. */
function tile(role: NonNullable<CampaignTask["machineResultRole"]>): CampaignTask {
  return {
    campaignId: "campaign", taskId: "task", ordinal: 0, taskName: "Task",
    state: "finished", contributorRef: "contributor", contributorLabel: "Ana",
    jobId: "job", trialId: "trial", reward: 1, machineResultRole: role,
    returnCount: 0, lastFailure: null, finishedAt: 1000, updatedAt: 1000,
  };
}

describe("campaign quality roles", () => {
  it("repaints a tile when a role backfill changes its quality meaning", () => {
    const base = { ordinal: 0, tile: tile("task_score"), selected: false, numbered: true };

    expect(sameTile(base, { ...base, tile: tile("execution_integrity") })).toBe(false);
  });

  it("shows integrity as neutral raw evidence while keeping its trial link", () => {
    render(<CampaignTaskGrid taskTotal={1} tiles={[tile("execution_integrity")]} range={null} />);

    const task = screen.getByRole("link", { name: /Execution integrity: 1\.00/ });
    expect(task).toHaveAttribute("href", "/trials/trial");
    expect(task).not.toHaveAttribute("style");
    expect(task).toHaveClass("bg-elev");
  });

  it("retains task-score colors and labels raw integrity values in the feed", () => {
    render(<><CampaignTaskGrid taskTotal={1} tiles={[tile("task_score")]} range={null} />
      <CampaignLiveFeed tiles={[tile("execution_integrity")]} /></>);

    expect(screen.getByRole("link", { name: /Task 1: Task.*1\.00/ })).toHaveAttribute("style");
    expect(screen.getByText("Ana · Execution integrity: 1.00")).toBeInTheDocument();
  });

  it("explains why completed technical evidence has no quality standing", () => {
    render(<CampaignStandings standing={campaignStanding([tile("execution_integrity")], [])} provisional={false} loading={false} />);

    expect(screen.getByText("Execution integrity is technical evidence and has no quality standing.")).toBeInTheDocument();
    expect(screen.queryByText(/No other run group covers/)).not.toBeInTheDocument();
  });
});

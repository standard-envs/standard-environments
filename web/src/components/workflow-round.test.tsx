import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { RoundChip, RoundSteps, WorkflowRound } from "./workflow-round";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("leaves a round's empty effort out of its line", () => {
  const round = {
    id: "made-up-round", lane: null, status: "built", createdAt: null, retryOf: null,
    agent: { cli: "claude", model: "made-up-model", effort: "" },
    stages: [], failure: null, retryBuild: null, retryPullRequest: null, kind: "lane", run: null, group: null, sources: [],
  };
  render(<WorkflowRound round={round} linked />);
  expect(screen.getByText(/^Round/).textContent).toBe("Round · claude · made-up-model");
});

it.each([
  ["starting", "Round starting", "text-accent"],
  ["plan_queued", "Plan queued", "text-accent"],
  ["planning", "Planning", "text-accent"],
  ["plan_ready", "Plan ready for review", "text-warn"],
  ["plan_in_master", "Plan done · in the master plan", "text-ok"],
  ["build_queued", "Build queued", "text-accent"],
  ["building", "Building", "text-accent"],
  ["pr_opening", "PR status unconfirmed", "text-accent"],
  ["pr_opened", "PR opened", "text-ok"],
  ["built", "Built", "text-ok"],
  ["not_published", "Not published", "text-warn"],
  ["plan_failed", "Plan failed", "text-err"],
  ["build_failed", "Build failed", "text-err"],
  ["pr_failed", "PR failed", "text-err"],
  ["future_status", "future_status", "text-muted"],
] as const)("renders round status %s as %s with %s", (status, label, tone) => {
  const { container } = render(<RoundChip status={status} />);
  expect(screen.getByText(label)).toHaveClass(tone);
  expect(container).not.toHaveTextContent("Opening the PR");
});

it("labels a running pull request step as unconfirmed while keeping recorded times and other labels", () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-25T14:25:00Z"));
  const fiveMinAgo = "2026-12-25T14:20:00Z";
  const tenMinAgo = "2026-12-25T14:15:00Z";

  const { rerender, container } = render(
    <RoundSteps
      stages={[
        { label: "plan", status: "done", startedAt: null, endedAt: tenMinAgo },
        { label: "build", status: "running", startedAt: fiveMinAgo, endedAt: null },
        { label: "pull_request", status: "running", startedAt: null, endedAt: null },
      ]}
    />,
  );
  expect(screen.getAllByRole("listitem").map((item) => item.textContent)).toEqual([
    "Plan done 10m ago",
    "Build running, started 5m ago",
    "Pull request status unconfirmed",
  ]);
  expect(screen.getByText("Pull request status unconfirmed")).toHaveClass("text-accent");
  expect(container).not.toHaveTextContent("Pull request running");

  rerender(
    <RoundSteps
      stages={[
        { label: "plan", status: "waiting", startedAt: null, endedAt: null },
        { label: "build", status: "skipped", startedAt: null, endedAt: null },
        { label: "pull_request", status: "running", startedAt: fiveMinAgo, endedAt: null },
      ]}
    />,
  );
  expect(screen.getAllByRole("listitem").map((item) => item.textContent)).toEqual([
    "Plan waiting",
    "Build skipped",
    "Pull request status unconfirmed, started 5m ago",
  ]);
  expect(screen.getByText("Pull request status unconfirmed, started 5m ago")).toHaveClass("text-accent");

  rerender(
    <RoundSteps
      stages={[
        { label: "plan", status: "running", startedAt: tenMinAgo, endedAt: null },
        { label: "build", status: "failed", startedAt: null, endedAt: fiveMinAgo },
        { label: "pull_request", status: "done", startedAt: null, endedAt: fiveMinAgo },
      ]}
    />,
  );
  expect(screen.getAllByRole("listitem").map((item) => item.textContent)).toEqual([
    "Plan running, started 10m ago",
    "Build failed 5m ago",
    "Pull request done 5m ago",
  ]);
  rerender(
    <RoundSteps
      stages={[
        { label: "pull_request", status: "waiting", startedAt: null, endedAt: null },
        { label: "build", status: "skipped", startedAt: null, endedAt: null },
        { label: "plan", status: "failed", startedAt: null, endedAt: tenMinAgo },
      ]}
    />,
  );
  expect(screen.getAllByRole("listitem").map((item) => item.textContent)).toEqual([
    "Pull request waiting",
    "Build skipped",
    "Plan failed 10m ago",
  ]);
});

it("uses unconfirmed wording in WorkflowRound with status", () => {
  const round = {
    id: "made-up-round", lane: "evals-prod", status: "pr_opening", createdAt: null, retryOf: null,
    agent: { cli: "codex", model: "made-up-model", effort: "high" },
    stages: [
      { label: "plan", status: "done", startedAt: null, endedAt: null },
      { label: "build", status: "done", startedAt: null, endedAt: null },
      { label: "pull_request", status: "running", startedAt: null, endedAt: null },
    ],
    failure: null, retryBuild: null, retryPullRequest: null, kind: "lane", run: "run-1", group: null, sources: [],
  };
  const { container } = render(<WorkflowRound round={round} linked withStatus />);
  expect(screen.getByText("PR status unconfirmed")).toHaveClass("text-accent");
  expect(screen.getByText("Pull request status unconfirmed")).toHaveClass("text-accent");
  expect(container).not.toHaveTextContent(/Opening the PR|Pull request running/);
});

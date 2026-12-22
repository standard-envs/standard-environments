import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import type { ImportedAttempt } from "@/data/runs-client";
import { historyGroups, ImportedAttempts } from "./imported-attempts";

const trial: ImportedAttempt = {
  trial_id: "a", job_id: "1", source_trial_id: null, version: null, executed: null,
  grader: null, revision: null, status: "partial", agent: "team-harness", models: [],
  started_at: null, earned: 67.79167, available: 100, cost_usd: null, unpriced: null,
  comparison: null, pass_at_k: {},
};

it("keeps partial evidence apart and shows earned points on the row", () => {
  const second = { ...trial, trial_id: "b", earned: 0, available: 4, status: "control" };
  render(<ImportedAttempts items={[trial, second]} />);
  expect(screen.getByText("67.79/100")).toBeVisible();
  expect(screen.getByText("0/4")).toBeVisible();
  expect(screen.getByRole("link", { name: /partial/, hidden: true })).toHaveAttribute("href", "/trials/a");
});

it("counts a regrade once and matches only proven rounds", () => {
  const rows = [trial, { ...trial, trial_id: "b", source_trial_id: "a" },
    { ...trial, trial_id: "c", comparison: "config" }, { ...trial, trial_id: "d", comparison: "config" }];
  expect(historyGroups(rows).map(([key, group]) => [key, group.length])).toEqual([["a", 2], ["config", 2]]);
  render(<ImportedAttempts items={[...rows, { ...trial, trial_id: "e", source_trial_id: "c", comparison: "config" }]} />);
  expect(screen.getByText("2 rounds")).toBeVisible();
});

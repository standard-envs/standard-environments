import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { Workflows } from "@/data/leaderboard-filters";
import { useLeaderboardStepFilters, useRememberLeaderboardSteps, useWorkflowScope } from "@/lib/workflow-scope-url";
import { TeamFacetBar } from "./team-facet-bar";

/** Exercise the actual form and the workflow scope shared by the leaderboard reads. */
function TeamFilters({ mode = "team" }: { mode?: "team" | "single" } = {}) {
  const scope = useWorkflowScope();
  return <TeamFacetBar scope={scope} rows={[]} workflows={{ modes: [mode], roles: [], label_keys: [], steps: [], counts: { [mode]: 1 } }} />;
}

afterEach(() => window.history.replaceState(null, "", "/"));

/** Render a mixed leaderboard after its results have retired the step in the link. */
function SettledFilters({ steps = ["review"] }: { steps?: string[] }) {
  const scope = useWorkflowScope();
  const [filters, remember] = useLeaderboardStepFilters(scope.filters, "mixed");
  const workflows: Workflows = { modes: ["single", "team", "mixed", "multi_step"], steps, roles: [], label_keys: [], counts: { team: 1, single: 1 } };
  useRememberLeaderboardSteps(remember, { data: { workflows }, dataUpdatedAt: 100, isPlaceholderData: false }, false);
  return <TeamFacetBar scope={{ ...scope, filters }} rows={[]} workflows={workflows} />;
}

it("clears just the linked step when Overall is the only option", () => {
  const params = new URLSearchParams({ step: "retired", kind: "team", group_by: "role", min_score: "0.5",
    max_score: "1", include_unscored: "true", seat_filter: JSON.stringify([{ role: ["builder"] }]) });
  window.history.replaceState(null, "", `/?${params}`);
  render(<SettledFilters steps={[]} />);
  const step = screen.getByLabelText("Step");
  expect(step).toHaveValue("");
  expect(within(step).getAllByRole("option")).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "Clear step" }));
  params.delete("step");
  expect(Object.fromEntries(new URLSearchParams(window.location.search))).toEqual(Object.fromEntries(params));
  expect(screen.queryByRole("button", { name: "Clear step" })).toBeNull();
});

it.each(["Group by", "Clear grouping", "Teams (1)", "Apply filters"])("keeps a retired URL step through %s until an explicit step edit or reset", (action) => {
  window.history.replaceState(null, "", "/?step=retired&group_by=label:missing");
  render(<SettledFilters />);
  expect(screen.getByLabelText("Step")).toHaveValue("");
  if (action === "Group by") {
    fireEvent.change(screen.getByLabelText(action), { target: { value: "role" } });
  } else {
    if (action === "Apply filters") {
      fireEvent.change(screen.getByLabelText("Role"), { target: { value: "builder" } });
      fireEvent.change(screen.getByLabelText("Minimum score"), { target: { value: "0.25" } });
    }
    fireEvent.click(screen.getByRole("button", { name: action }));
  }
  const params = new URLSearchParams(window.location.search);
  expect(params.get("step")).toBe("retired");
  expect(screen.getByLabelText("Step")).toHaveValue("");
  if (action === "Group by") expect(params.get("group_by")).toBe("role");
  if (action === "Clear grouping") expect(params.has("group_by")).toBe(false);
  if (action === "Teams (1)") expect(params.get("kind")).toBe("team");
  if (action === "Apply filters") {
    expect(params.get("min_score")).toBe("0.25");
    expect(JSON.parse(params.get("seat_filter")!)).toEqual([{ role: ["builder"] }]);
  }
  if (action === "Clear grouping") {
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
  } else {
    fireEvent.change(screen.getByLabelText("Step"), { target: { value: "review" } });
    expect(new URLSearchParams(window.location.search).get("step")).toBe("review");
    fireEvent.change(screen.getByLabelText("Step"), { target: { value: "" } });
  }
  expect(new URLSearchParams(window.location.search).has("step")).toBe(false);
});

it("adds three seat predicates and removes one without changing the remaining draft values", () => {
  render(<TeamFilters />);
  const add = screen.getByRole("button", { name: /^Add (?:second )?seat filter$/ });
  fireEvent.click(add);
  fireEvent.click(add);
  const first = within(screen.getByRole("group", { name: "Seat filter" }));
  const second = within(screen.getByRole("group", { name: "Second seat filter" }));
  const third = within(screen.getByRole("group", { name: "Seat filter 3" }));
  fireEvent.change(first.getByLabelText("Role"), { target: { value: "builder" } });
  fireEvent.change(second.getByLabelText("Role"), { target: { value: "reviewer" } });
  fireEvent.change(third.getByLabelText("Role"), { target: { value: "lead" } });
  fireEvent.click(first.getByRole("button", { name: "Remove seat filter 1" }));
  fireEvent.click(add);
  fireEvent.change(within(screen.getByRole("group", { name: "Seat filter 3" })).getByLabelText("Role"), { target: { value: "observer" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));

  const predicates = new URLSearchParams(window.location.search).get("seat_filter");
  expect(JSON.parse(predicates!)).toEqual([{ role: ["reviewer"] }, { role: ["lead"] }, { role: ["observer"] }]);
});

it("clears a retired step while keeping the score bound on a single-only leaderboard", () => {
  window.history.replaceState(null, "", "/?step=retired&min_score=0.5");
  render(<TeamFilters mode="single" />);

  const step = screen.getByRole("combobox", { name: "Step" });
  expect(step).toHaveValue("retired");
  fireEvent.change(step, { target: { value: "" } });
  const search = new URLSearchParams(window.location.search);
  expect(search.get("step")).toBeNull();
  expect(search.get("min_score")).toBe("0.5");
});

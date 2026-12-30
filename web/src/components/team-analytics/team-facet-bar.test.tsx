import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { useWorkflowScope } from "@/lib/workflow-scope-url";
import { TeamFacetBar } from "./team-facet-bar";

/** Exercise the actual form and the workflow scope shared by the leaderboard reads. */
function TeamFilters({ mode = "team" }: { mode?: "team" | "single" } = {}) {
  const scope = useWorkflowScope();
  return <TeamFacetBar scope={scope} rows={[]} workflows={{ modes: [mode], roles: [], label_keys: [], steps: [], counts: { [mode]: 1 } }} />;
}

afterEach(() => window.history.replaceState(null, "", "/"));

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

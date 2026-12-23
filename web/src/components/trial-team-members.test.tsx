import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { trialWireSchema } from "@/data/client";

import { TrialTeamMembers } from "./trial-team-members";

/** Seats as the API sends them: three the platform planned, then one an import observed. */
const SEATS = trialWireSchema.shape.team_members.parse([
  { seat_name: "lead", planned_cli: "codex", planned_model: "gpt-6-luna", lifecycle_status: "completed" },
  { seat_name: "worker", planned_cli: "codex", planned_model: "gpt-6-luna", planned_reasoning: "xhigh", lifecycle_status: "completed" },
  { seat_name: "fixed", planned_cli: "script", lifecycle_status: "completed" },
  { seat_name: "imported", observed_cli: "claude-code", observed_model: "claude-opus-5-5", lifecycle_status: "completed" },
]);

it.each([
  ["a planned model seat with no level", "lead", "codex · gpt-6-luna · default effort"],
  ["a planned level", "worker", "codex · gpt-6-luna · xhigh"],
  ["a script", "fixed", "script"],
  ["a seat with no plan", "imported", "claude-code · claude-opus-5-5"],
])("shows the effort of %s", /** The second cell is the seat's harness, model and effort. */ (_case, seat, shown) => {
  render(<TrialTeamMembers members={SEATS} />);
  expect(screen.getByText(seat).closest("tr")?.children[1].textContent).toBe(shown);
});

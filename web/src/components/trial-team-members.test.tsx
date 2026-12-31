import { render, screen, within } from "@testing-library/react";
import { expect, it } from "vitest";

import { trialWireSchema } from "@/data/client";

import { TrialTeamMembers } from "./trial-team-members";

/** Seats as the API sends them: five the platform planned, then two an import observed. */
const SEATS = trialWireSchema.shape.team_members.parse([
  { seat_name: "lead", planned_cli: "codex", planned_model: "gpt-6-luna", lifecycle_status: "completed" },
  { seat_name: "worker", planned_cli: "codex", planned_model: "gpt-6-luna", planned_reasoning: "xhigh", lifecycle_status: "completed" },
  { seat_name: "fixed", planned_cli: "script", lifecycle_status: "completed" },
  { seat_name: "kept", planned_cli: "codex", planned_model: "gpt-6-luna", planned_reasoning: "high", observed_reasoning: "high", lifecycle_status: "completed" },
  { seat_name: "lowered", planned_cli: "codex", planned_model: "gpt-6-luna", planned_reasoning: "xhigh", observed_reasoning: "high", lifecycle_status: "completed" },
  { seat_name: "imported", observed_cli: "claude-code", observed_model: "claude-opus-5-5", lifecycle_status: "completed" },
  { seat_name: "logged", observed_cli: "claude-code", observed_model: "claude-opus-5-5", observed_reasoning: "max", lifecycle_status: "completed" },
]);

it.each([
  ["a planned model seat with no level", "lead", "codex · gpt-6-luna · default effort"],
  ["a planned level", "worker", "codex · gpt-6-luna · xhigh"],
  ["a script", "fixed", "script"],
  ["a level it ran at as planned", "kept", "codex · gpt-6-luna · high"],
  ["a level it did not run at", "lowered", "codex · gpt-6-luna · high (planned xhigh)"],
  ["a seat with no plan", "imported", "claude-code · claude-opus-5-5"],
  ["a level its own log named", "logged", "claude-code · claude-opus-5-5 · max"],
])("shows the effort of %s", /** The second cell is the seat's harness, model and effort. */ (_case, seat, shown) => {
  render(<TrialTeamMembers members={SEATS} />);
  expect(screen.getByText(seat).closest("tr")?.children[1].textContent).toBe(shown);
});

it("shows a zero as a score and an idle seat as not used, and calls a seat ungraded only once a part lists it", () => {
  render(<TrialTeamMembers members={SEATS} scores={new Map([
    ["lead", { score: 0 }], ["worker", { score: 0.625 }], ["fixed", { notUsed: true }],
    ["kept", { notUsed: true, conflict: true }], ["lowered", { conflict: true }], ["logged", {}],
  ])} />);
  const column = screen.getAllByRole("columnheader").findIndex((head) => head.textContent === "Score");
  /** One seat's Score cell. */
  const cell = (seat: string) => screen.getByText(seat).closest("tr")!.children[column];
  expect(["lead", "worker", "fixed", "kept", "lowered", "logged", "imported"].map((seat) => cell(seat).textContent))
    .toEqual(["0.00", "0.63", "not used", "not usedconflict", "—conflict", "—", "—"]);
  // A label on a plain span has no role to name, so the dash is found by its role.
  for (const [seat, name] of [["lowered", "Ungraded"], ["logged", "Ungraded"], ["imported", "Unavailable"]])
    expect(within(cell(seat) as HTMLElement).getByRole("img", { name })).toHaveTextContent("—");
  expect(screen.getAllByText("conflict")[0]).toHaveClass("text-warn");
});

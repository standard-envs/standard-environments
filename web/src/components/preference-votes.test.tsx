import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { ReviewedRuns } from "./preference-votes";

/** A voted run that recorded no model, under *agent*. */
const run = (trial_id: string, agent: string) => ({ trial_id, agent, agent_version: null, model: null });

it("links a team run by its harness when it recorded no model", () => {
  render(<ReviewedRuns runs={[run("t1", "team-harness"), run("t2", "codex")]} />);

  expect(screen.getByRole("link", { name: "team-harness" })).toHaveAttribute("href", "/trials/t1");
  expect(screen.getByRole("link", { name: "no model" })).toHaveAttribute("href", "/trials/t2");
});

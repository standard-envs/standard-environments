import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { WorkflowRound } from "./workflow-round";

afterEach(cleanup);

it("leaves a round's empty effort out of its line", () => {
  const round = {
    id: "made-up-round", lane: null, status: "built", createdAt: null, retryOf: null,
    agent: { cli: "claude", model: "made-up-model", effort: "" },
    stages: [], failure: null, retryBuild: null, retryPullRequest: null, kind: "lane", run: null, group: null, sources: [],
  };
  render(<WorkflowRound round={round} linked />);
  expect(screen.getByText(/^Round/).textContent).toBe("Round · claude · made-up-model");
});

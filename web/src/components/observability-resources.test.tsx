import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import type { ExecutionMetrics } from "@/data/observability";

import { ResourcePanels } from "./observability-resources";

afterEach(cleanup);

/** One scored execution of *task* whose agent phase took *seconds*. */
function execution(task: string, seconds: number): ExecutionMetrics {
  return {
    execution_id: task, trial_id: task, task_id: task, task_name: task, capability: "Coding", configuration: {},
    harness: "codex", model: "model", outcome: "scored", reward: 1, trace_status: "available", criteria: [],
    metrics: { agent_execution_seconds: { value: seconds, source: "harbor", covered: 1, eligible: 1 } }, tools: {},
  } as unknown as ExecutionMetrics;
}

it("labels agent time as a clock duration and keeps the exact seconds in its tooltip", () => {
  render(<ResourcePanels unit="task" groups={[{ label: "org/task", executions: [execution("org/task", 600.4)] }]} />);

  const bar = screen.getByRole("button", { name: "org/task 10:00 · 1/1 measured" });
  expect(bar).toHaveAttribute("title", "org/task: 10:00 (600.4 s) · 1/1 measured");
});

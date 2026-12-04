import { afterEach, expect, it, vi } from "vitest";

import { fetchTraceLaneTrajectory } from "./traces-client";

/** Answer the lane display route with *steps* fragments for a display that says it holds *stepCount*. */
function serveDisplay(steps: number, stepCount: number) {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({
    metadata: { schema_version: "ATIF-v1.5", agent: { name: "codex" }, session_id: "lead", step_count: stepCount },
    chunks: Array.from({ length: steps }, (_, index) => ({
      chunk_index: index, step_index: index, part_index: 0, part_count: 1,
      content: JSON.stringify({ step_id: index + 1, source: "agent", message: `step ${index + 1}` }),
    })),
    total_bytes: 256,
  }), { status: 200 })));
}

afterEach(() => vi.unstubAllGlobals());

it("decodes a lane's whole display into the trajectory the viewer plays", async () => {
  serveDisplay(2, 2);

  const trajectory = await fetchTraceLaneTrajectory("lane-1");

  expect(trajectory.session_id).toBe("lead");
  expect(trajectory.steps.map((step) => step.message)).toEqual(["step 1", "step 2"]);
});

it("refuses a display holding fewer steps than it declares instead of playing a cut transcript", async () => {
  serveDisplay(1, 2);

  await expect(fetchTraceLaneTrajectory("lane-1")).rejects.toThrow("Incomplete prepared trajectory.");
});

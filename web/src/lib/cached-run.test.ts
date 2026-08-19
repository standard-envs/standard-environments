import { describe, expect, it } from "vitest";

import type { TrialSummary } from "@/contracts";

import { latestCachedTrialForAgent } from "./cached-run";

const trial = (id: string, agent: string): TrialSummary => ({
  id,
  agent,
  taskId: "task",
  model: "default",
  status: "complete",
  score: 1,
  costUsd: 0,
  startedAt: "2026-01-01T00:00:00Z",
});

describe("latestCachedTrialForAgent", () => {
  it("replays the selected agent rather than the first unrelated trial", () => {
    const trials = [trial("new-claude", "claude-code"), trial("codex", "codex")];

    expect(latestCachedTrialForAgent(trials, "codex")?.id).toBe("codex");
  });

  it("does not pretend it can launch when that agent has no cached trial", () => {
    expect(latestCachedTrialForAgent([trial("claude", "claude-code")], "codex"))
      .toBeUndefined();
  });
});

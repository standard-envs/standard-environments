import { describe, expect, it } from "vitest";

import { modelOrFallback, readRunEnding, seatTraces } from "@/lib/team-run";

/** A trial's or one step's result with *team* as the harness records it. */
const record = (ended: string, seats: object) => ({ agent_result: { metadata: { team: { ended, seats } } } });

describe("modelOrFallback", () => {
  it("prints no fallback for a team run", () => {
    expect(modelOrFallback("team-harness", null, "runtime default")).toBeNull();
  });

  it("keeps a recorded model, and any other run's fallback", () => {
    expect(modelOrFallback("team-harness", "gpt-6", "runtime default")).toBe("gpt-6");
    expect(modelOrFallback("codex", null, "runtime default")).toBe("runtime default");
  });
});

describe("readRunEnding", () => {
  it("reads how the team ended, the exception's message and each failed seat's error", () => {
    expect(readRunEnding({
      ...record("timeout", { agent7: { error: "NonZeroAgentExitCodeError" }, agent1: { status: "timed_out" } }),
      exception_info: { exception_message: "Agent execution timed out after 1800.0 seconds" },
    })).toEqual({
      teamEnded: "timeout",
      message: "Agent execution timed out after 1800.0 seconds",
      seatErrors: { agent7: "NonZeroAgentExitCodeError" },
    });
  });

  it("takes the last step's ending and keeps every step's seat error once", () => {
    expect(readRunEnding({ step_results: [
      record("all finished", { a: { error: "RuntimeError" } }),
      record("stop-rule finished", { a: { error: "TimeoutError" } }),
      record("stop-rule finished", { a: { error: "TimeoutError" } }),
    ] })).toEqual({ teamEnded: "stop-rule finished", message: null, seatErrors: { a: "RuntimeError, TimeoutError" } });
  });

  it("reads nothing from a payload the viewer is not given", () => {
    expect(readRunEnding(undefined)).toEqual({ teamEnded: null, message: null, seatErrors: {} });
  });
});

/** The labels a trial's trace names give, in their order. */
const labels = (names: readonly string[]) => seatTraces(names.map((name) => ({ name }))).map((trace) => trace.label);

it("lists a team's transcripts with the unnumbered names first, then in number order", () => {
  expect(labels([
    "agent/agent1/trajectory.json", "agent/agent10/trajectory.json", "agent/agent2/trajectory.json",
    "agent/orchestrator/trajectory.json",
  ])).toEqual(["orchestrator", "agent1", "agent2", "agent10"]);
});

it("keeps the agents of each step together and names the step", () => {
  expect(labels([
    "steps/solve/agent/agent1/trajectory.json", "steps/plan/agent/agent1/trajectory.json",
    "steps/solve/agent/lead/trajectory.json", "steps/plan/agent/lead/trajectory.json",
  ])).toEqual(["plan · lead", "plan · agent1", "solve · lead", "solve · agent1"]);
});

it("takes no other file for an agent's transcript", () => {
  expect(labels([
    "agent/trajectory.json", "agent/root-trajectory.json", "steps/solve/agent/trajectory.json", "harbor.log",
    "agent/agent1/log.txt", "artifacts/agent/agent1/trajectory.json", "agent/agent1/nested/trajectory.json",
  ])).toEqual([]);
});

it("knows an agent's ATIF v2 files, and lists an agent with several formats once by its v1 one", () => {
  const rows = ["atif.tar.zst", "atif-e.jsonl", "atif.jsonl", "json"].map((kind) => ({ name: `agent/lead/trajectory.${kind}` }));
  for (const row of rows) expect(seatTraces([row]).map((trace) => trace.row)).toEqual([row]);
  expect(seatTraces(rows).map((trace) => trace.row.name)).toEqual(["agent/lead/trajectory.json"]);
  expect(seatTraces(rows.slice(0, 3)).map((trace) => trace.row.name)).toEqual(["agent/lead/trajectory.atif.jsonl"]);
  expect(labels(["agent/lead/trajectory.atif", "agent/lead/other.atif.jsonl", "agent/trajectory.atif.jsonl"])).toEqual([]);
});

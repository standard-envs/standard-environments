import { describe, expect, it } from "vitest";

import { modelOrFallback, readRunEnding, readTeamMessages, seatTraces } from "@/lib/team-run";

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

describe("readTeamMessages", () => {
  const sent = (n: number, text: string) => ({ n, from: "orchestrator", to: ["agent1", "agent2"], utc: "2026-12-24T15:15:56.912098Z", text });

  it("keeps a message with no number, after the numbered ones, as ingest counts it", () => {
    const messages = readTeamMessages([JSON.stringify([{ ...sent(2, "unnumbered"), n: undefined }, sent(1, "ping")])]);
    expect(messages.map(({ n, text }) => [n, text])).toEqual([[1, "ping"], [null, "unnumbered"]]);
  });

  it("lists each message once when a later step's file repeats the earlier ones", () => {
    const messages = readTeamMessages([JSON.stringify([sent(1, "ping")]), JSON.stringify({ messages: [sent(1, "ping"), sent(2, "pong")] })]);
    expect(messages.map(({ text }) => text)).toEqual(["ping", "pong"]);
    expect(messages[0]).toMatchObject({ from: "orchestrator", to: "agent1, agent2", utc: "2026-12-24T15:15:56.912098Z" });
  });

  it("says a message the hub saved with a null recipient went to all, and names none for any other", () => {
    const rows = [{ ...sent(1, "all"), to: null }, { ...sent(2, "missing"), to: undefined }, { ...sent(3, "malformed"), to: "agent1" }];
    expect(readTeamMessages([JSON.stringify(rows)]).map(({ to }) => to)).toEqual(["all", "", ""]);
  });

  it("skips a file and a row it cannot read", () => {
    expect(readTeamMessages(["not json", JSON.stringify([null, { n: 3 }, sent(4, "kept")])]).map(({ text }) => text)).toEqual(["kept"]);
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

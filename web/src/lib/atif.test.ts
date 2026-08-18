import { describe, expect, it } from "vitest";

import type { AtifStep, AtifTrajectory, RealTrialRecord } from "@/contracts/atif";

import {
  callSignature,
  deriveRun,
  filterSteps,
  isFailureContent,
  mergeSteps,
  parseObservation,
  resumeCursor,
  STALL_FLOOR_MS,
} from "./atif";
import claudeCodeSample from "@/data/real/sample-claude-code.json";
import codexSample from "@/data/real/sample-codex.json";

/**
 * Two real trials of the SAME task by different agents, vendored verbatim by
 * `scripts/extract-trials.mjs`. They are the point of these tests: codex and
 * claude-code disagree about how `observation` and per-step cost are encoded,
 * and every regression this file is guarding against is one an invented
 * fixture would have agreed with itself about.
 */
const CODEX = codexSample as unknown as RealTrialRecord;
const CLAUDE = claudeCodeSample as unknown as RealTrialRecord;

/* ── synthetic helpers, for the cases real data cannot stage on demand ── */

function step(over: Partial<AtifStep> & Pick<AtifStep, "step_id">): AtifStep {
  return { source: "agent", ...over };
}

function trajectoryOf(steps: readonly AtifStep[], over: Partial<AtifTrajectory> = {}): AtifTrajectory {
  return {
    schema_version: "ATIF-v1.7",
    agent: { name: "test-agent", model_name: "test-model" },
    steps,
    ...over,
  };
}

/* ─────────────────────────────────────────────────────────────────────── */

describe("real corpus", () => {
  it("both vendored trials are the same task run by different agents", () => {
    expect(CODEX.taskName).toBe(CLAUDE.taskName);
    expect(CODEX.trajectory.agent.name).toBe("codex");
    expect(CLAUDE.trajectory.agent.name).toBe("claude-code");
  });

  it("derives a run from each without losing steps", () => {
    for (const record of [CODEX, CLAUDE]) {
      const run = deriveRun(record.trajectory);
      expect(run.summary.stepCount).toBe(record.trajectory.steps.length);
      expect(run.summary.schemaVersion).toBe("ATIF-v1.7");
      expect(run.summary.agent).toBe(record.trajectory.agent.name);
    }
  });

  it("recovers tool results from BOTH observation encodings", () => {
    // The regression that motivated `parseObservation`: claude-code encodes
    // the observation object as a JSON string, so a viewer that only handles
    // the object shape shows every claude-code tool call as resultless.
    for (const record of [CODEX, CLAUDE]) {
      const run = deriveRun(record.trajectory);
      const calls = run.steps.flatMap((s) => s.toolCalls);
      expect(calls.length).toBeGreaterThan(0);
      expect(calls.some((c) => c.result !== null)).toBe(true);
    }
  });

  it("knows codex reports per-step cost and claude-code does not", () => {
    const codex = deriveRun(CODEX.trajectory);
    const claude = deriveRun(CLAUDE.trajectory);

    expect(codex.summary.costKnownPerStep).toBe(true);
    expect(codex.steps.some((s) => s.costUsd !== null)).toBe(true);

    expect(claude.summary.costKnownPerStep).toBe(false);
    expect(claude.steps.every((s) => s.costUsd === null)).toBe(true);
    // …but the run total is still known, from `final_metrics`.
    expect(claude.summary.costUsd).toBeGreaterThan(0);
  });

  it("never reports a cumulative cost the agent did not supply", () => {
    // Drawing 0.00 where there is no number is the specific dishonesty this
    // guards: the UI must render a dash, so the model must give it null.
    const claude = deriveRun(CLAUDE.trajectory);
    expect(claude.steps.every((s) => s.cumulativeCostUsd === null)).toBe(true);
  });

  it("accumulates per-step cost monotonically up to the run total", () => {
    const run = deriveRun(CODEX.trajectory);
    const withCost = run.steps.filter((s) => s.cumulativeCostUsd !== null);
    const totals = withCost.map((s) => s.cumulativeCostUsd as number);

    for (let i = 1; i < totals.length; i += 1) {
      expect(totals[i]).toBeGreaterThanOrEqual(totals[i - 1]);
    }
    expect(totals.at(-1)).toBeCloseTo(run.summary.costUsd as number, 6);
  });

  it("builds a tool histogram that accounts for every call", () => {
    const run = deriveRun(CODEX.trajectory);
    const histogramTotal = run.tools.reduce((n, t) => n + t.calls, 0);
    expect(histogramTotal).toBe(run.summary.toolCallCount);
    expect(run.tools).toEqual([...run.tools].sort((a, b) => b.calls - a.calls || a.name.localeCompare(b.name)));
  });

  it("finds the real `[not found: /app]` failures in the corpus", () => {
    // Both agents hit a wrong-path probe early in this task. If this stops
    // being true the marker list has drifted away from the data.
    const anyFailure = [CODEX, CLAUDE].some((r) => deriveRun(r.trajectory).shape.failureSteps.length > 0);
    expect(anyFailure).toBe(true);
  });
});

describe("parseObservation", () => {
  it("returns [] for null, undefined, and empty strings", () => {
    expect(parseObservation(null)).toEqual([]);
    expect(parseObservation(undefined)).toEqual([]);
    expect(parseObservation("   ")).toEqual([]);
  });

  it("reads the structured form", () => {
    expect(parseObservation({ results: [{ source_call_id: "a", content: "x" }] })).toEqual([
      { source_call_id: "a", content: "x" },
    ]);
  });

  it("reads the JSON-string form", () => {
    expect(parseObservation('{"results":[{"source_call_id":"a","content":"x"}]}')).toEqual([
      { source_call_id: "a", content: "x" },
    ]);
  });

  it("keeps free text as one unkeyed result rather than dropping it", () => {
    expect(parseObservation("plain output")).toEqual([{ source_call_id: "", content: "plain output" }]);
  });

  it("keeps JSON-looking text that does not parse", () => {
    const broken = '{"results": [truncated';
    expect(parseObservation(broken)).toEqual([{ source_call_id: "", content: broken }]);
  });

  it("treats a structured observation with no results as empty", () => {
    expect(parseObservation({})).toEqual([]);
  });
});

describe("isFailureContent", () => {
  it("matches real markers case-insensitively", () => {
    expect(isFailureContent('Output:\n{"result":"[not found: /app]"}')).toBe(true);
    expect(isFailureContent("Traceback (most recent call last):")).toBe(true);
    expect(isFailureContent("bash: foo: command not found")).toBe(true);
    expect(isFailureContent("NO SUCH FILE OR DIRECTORY")).toBe(true);
  });

  it("does not fire on ordinary prose or a successful result", () => {
    expect(isFailureContent("Wrote reconciliation.xlsx (41 KB)")).toBe(false);
    expect(isFailureContent("found 12 matching rows")).toBe(false);
    // "error" as a word in prose must not trip it — only the JSON key does.
    expect(isFailureContent("no error occurred")).toBe(false);
  });
});

describe("callSignature", () => {
  it("is stable across argument key order", () => {
    const a = callSignature({ tool_call_id: "1", function_name: "read", arguments: { a: 1, b: 2 } });
    const b = callSignature({ tool_call_id: "2", function_name: "read", arguments: { b: 2, a: 1 } });
    expect(a).toBe(b);
  });

  it("ignores the call id, which is unique per call by construction", () => {
    const a = callSignature({ tool_call_id: "call_x", function_name: "read", arguments: { p: "/a" } });
    const b = callSignature({ tool_call_id: "call_y", function_name: "read", arguments: { p: "/a" } });
    expect(a).toBe(b);
  });

  it("separates different arguments and different tools", () => {
    const base = { tool_call_id: "1", arguments: { p: "/a" } };
    expect(callSignature({ ...base, function_name: "read" })).not.toBe(
      callSignature({ ...base, function_name: "write" }),
    );
    expect(callSignature({ ...base, function_name: "read" })).not.toBe(
      callSignature({ tool_call_id: "1", function_name: "read", arguments: { p: "/b" } }),
    );
  });

  it("sorts nested object keys too", () => {
    const a = callSignature({
      tool_call_id: "1",
      function_name: "f",
      arguments: { o: { z: 1, a: [{ y: 1, x: 2 }] } },
    });
    const b = callSignature({
      tool_call_id: "1",
      function_name: "f",
      arguments: { o: { a: [{ x: 2, y: 1 }], z: 1 } },
    });
    expect(a).toBe(b);
  });
});

describe("repeat detection", () => {
  const call = (id: string, path: string) => ({
    tool_call_id: id,
    function_name: "read_file",
    arguments: { path },
  });

  it("marks the second identical call, not the first", () => {
    const run = deriveRun(
      trajectoryOf([
        step({ step_id: 1, tool_calls: [call("a", "/x")] }),
        step({ step_id: 2, tool_calls: [call("b", "/x")] }),
      ]),
    );
    expect(run.steps[0].isRepeat).toBe(false);
    expect(run.steps[1].isRepeat).toBe(true);
    expect(run.shape.repeatSteps).toEqual([2]);
  });

  it("does not mark a step whose calls are only partly repeats", () => {
    const run = deriveRun(
      trajectoryOf([
        step({ step_id: 1, tool_calls: [call("a", "/x")] }),
        step({ step_id: 2, tool_calls: [call("b", "/x"), call("c", "/y")] }),
      ]),
    );
    expect(run.steps[1].isRepeat).toBe(false);
  });

  it("never marks a prose-only step, which has no calls to repeat", () => {
    const run = deriveRun(
      trajectoryOf([step({ step_id: 1, message: "thinking" }), step({ step_id: 2, message: "still thinking" })]),
    );
    expect(run.shape.repeatSteps).toEqual([]);
  });

  it("counts the longest consecutive repeat streak", () => {
    const run = deriveRun(
      trajectoryOf([
        step({ step_id: 1, tool_calls: [call("a", "/x")] }),
        step({ step_id: 2, tool_calls: [call("b", "/x")] }),
        step({ step_id: 3, tool_calls: [call("c", "/x")] }),
        step({ step_id: 4, tool_calls: [call("d", "/new")] }),
        step({ step_id: 5, tool_calls: [call("e", "/new")] }),
      ]),
    );
    expect(run.shape.longestRepeatStreak).toBe(2);
  });

  it("numbers occurrences so the UI can say '3rd identical call'", () => {
    const run = deriveRun(
      trajectoryOf([
        step({ step_id: 1, tool_calls: [call("a", "/x")] }),
        step({ step_id: 2, tool_calls: [call("b", "/x")] }),
        step({ step_id: 3, tool_calls: [call("c", "/x")] }),
      ]),
    );
    expect(run.steps.map((s) => s.toolCalls[0].occurrence)).toEqual([1, 2, 3]);
  });
});

describe("timing and stalls", () => {
  const at = (seconds: number) => new Date(Date.UTC(2026, 7, 17, 12, 0, seconds)).toISOString();

  it("computes elapsed from the first timed step and duration to the next", () => {
    const run = deriveRun(
      trajectoryOf([
        step({ step_id: 1, timestamp: at(0) }),
        step({ step_id: 2, timestamp: at(2) }),
        step({ step_id: 3, timestamp: at(5) }),
      ]),
    );
    expect(run.steps.map((s) => s.elapsedMs)).toEqual([0, 2000, 5000]);
    expect(run.steps.map((s) => s.durationMs)).toEqual([2000, 3000, null]);
    expect(run.summary.wallMs).toBe(5000);
  });

  it("flags a gap above the floor even in an otherwise slow run", () => {
    const run = deriveRun(
      trajectoryOf([
        step({ step_id: 1, timestamp: at(0) }),
        step({ step_id: 2, timestamp: at(1) }),
        step({ step_id: 3, timestamp: at(2) }),
        step({ step_id: 4, timestamp: at(2 + STALL_FLOOR_MS / 1000) }),
      ]),
    );
    expect(run.shape.stallSteps).toEqual([4]);
    expect(run.shape.stallThresholdMs).toBe(STALL_FLOOR_MS);
  });

  it("does not call a uniformly slow run one long stall", () => {
    // Ten steps 20s apart: every gap is above the floor, but none is an
    // outlier. A threshold that is only a floor would flag all nine.
    const steps = Array.from({ length: 10 }, (_, i) => step({ step_id: i + 1, timestamp: at(i * 20) }));
    const run = deriveRun(trajectoryOf(steps));
    expect(run.shape.stallSteps).toEqual([]);
  });

  it("flags the outlier inside a uniformly slow run", () => {
    const steps = Array.from({ length: 9 }, (_, i) => step({ step_id: i + 1, timestamp: at(i * 20) }));
    steps.push(step({ step_id: 10, timestamp: at(8 * 20 + 200) }));
    const run = deriveRun(trajectoryOf(steps));
    expect(run.shape.stallSteps).toEqual([10]);
  });

  it("leaves timings null rather than guessing when timestamps are absent", () => {
    const run = deriveRun(trajectoryOf([step({ step_id: 1 }), step({ step_id: 2 })]));
    expect(run.steps.every((s) => s.elapsedMs === null && s.durationMs === null)).toBe(true);
    expect(run.summary.wallMs).toBeNull();
    expect(run.shape.stallThresholdMs).toBeNull();
    expect(run.shape.stallSteps).toEqual([]);
  });
});

describe("completeness", () => {
  it("is incomplete until final_metrics lands", () => {
    const running = deriveRun(trajectoryOf([step({ step_id: 1 })]));
    expect(running.summary.complete).toBe(false);

    const done = deriveRun(trajectoryOf([step({ step_id: 1 })], { final_metrics: { total_cost_usd: 0.5 } }));
    expect(done.summary.complete).toBe(true);
    expect(done.summary.costUsd).toBe(0.5);
  });

  it("falls back to the per-step sum while a trial is still running", () => {
    const run = deriveRun(
      trajectoryOf([
        step({ step_id: 1, metrics: { cost_usd: 0.25 } }),
        step({ step_id: 2, metrics: { cost_usd: 0.25 } }),
      ]),
    );
    expect(run.summary.complete).toBe(false);
    expect(run.summary.costUsd).toBeCloseTo(0.5, 10);
  });

  it("sorts by step_id rather than trusting file order", () => {
    const run = deriveRun(trajectoryOf([step({ step_id: 3 }), step({ step_id: 1 }), step({ step_id: 2 })]));
    expect(run.steps.map((s) => s.stepId)).toEqual([1, 2, 3]);
  });

  it("handles an empty trajectory without throwing", () => {
    const run = deriveRun(trajectoryOf([]));
    expect(run.summary.stepCount).toBe(0);
    expect(run.summary.toolCallCount).toBe(0);
    expect(run.tools).toEqual([]);
  });
});

describe("filterSteps", () => {
  const run = deriveRun(CODEX.trajectory);
  const steps = run.steps;

  it("is the identity for an empty filter", () => {
    expect(filterSteps(steps, {})).toEqual(steps);
    expect(filterSteps(steps, { sources: [] })).toEqual(steps);
  });

  it("keeps only the named sources", () => {
    const agentOnly = filterSteps(steps, { sources: ["agent"] });
    expect(agentOnly.length).toBeGreaterThan(0);
    expect(agentOnly.every((s) => s.source === "agent")).toBe(true);
    expect(agentOnly.length).toBeLessThan(steps.length);
  });

  it("keeps only steps calling a given tool", () => {
    const tool = run.tools[0].name;
    const filtered = filterSteps(steps, { tool });
    expect(filtered.length).toBeGreaterThan(0);
    expect(filtered.every((s) => s.toolCalls.some((c) => c.name === tool))).toBe(true);
  });

  it("keeps only failures and only repeats", () => {
    expect(filterSteps(steps, { onlyFailures: true }).every((s) => s.hasFailure)).toBe(true);
    expect(filterSteps(steps, { onlyRepeats: true }).every((s) => s.isRepeat)).toBe(true);
  });

  it("searches messages, tool names, arguments and results", () => {
    const tool = run.tools[0].name;
    expect(filterSteps(steps, { query: tool }).length).toBeGreaterThan(0);
    expect(filterSteps(steps, { query: "zzz-no-such-content-zzz" })).toEqual([]);
  });

  it("is case-insensitive and ignores surrounding whitespace", () => {
    const tool = run.tools[0].name;
    expect(filterSteps(steps, { query: `  ${tool.toUpperCase()}  ` }).length).toBe(
      filterSteps(steps, { query: tool }).length,
    );
  });

  it("combines filters conjunctively", () => {
    const both = filterSteps(steps, { sources: ["agent"], onlyFailures: true });
    expect(both.every((s) => s.source === "agent" && s.hasFailure)).toBe(true);
  });
});

describe("mergeSteps + resumeCursor", () => {
  it("appends and keeps step_id order", () => {
    const merged = mergeSteps([step({ step_id: 1 }), step({ step_id: 3 })], [step({ step_id: 2 })]);
    expect(merged.map((s) => s.step_id)).toEqual([1, 2, 3]);
  });

  it("replaces a redelivered step with the later payload", () => {
    // A step is written before its observation exists; the second delivery is
    // the complete one, so last-write-wins is the correct rule, not first.
    const merged = mergeSteps(
      [step({ step_id: 1, message: "issuing call" })],
      [step({ step_id: 1, message: "issuing call", observation: { results: [] } })],
    );
    expect(merged).toHaveLength(1);
    expect(merged[0].observation).toEqual({ results: [] });
  });

  it("returns the existing array untouched when nothing arrives", () => {
    const existing = [step({ step_id: 1 })];
    expect(mergeSteps(existing, [])).toBe(existing);
  });

  it("reports the resume cursor, and null before anything lands", () => {
    expect(resumeCursor([])).toBeNull();
    expect(resumeCursor([step({ step_id: 4 }), step({ step_id: 9 }), step({ step_id: 2 })])).toBe(9);
  });

  it("survives a replayed batch without duplicating steps", () => {
    const batch = [step({ step_id: 1 }), step({ step_id: 2 })];
    const once = mergeSteps([], batch);
    const twice = mergeSteps(once, batch);
    expect(twice.map((s) => s.step_id)).toEqual([1, 2]);
  });
});

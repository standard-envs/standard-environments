import { describe, expect, it } from "vitest";

import type { AtifStep, AtifTrajectory, RealTrialRecord } from "@/contracts/atif";

import {
  callSignature,
  containsSecret,
  deriveRun,
  detectAtifFormat,
  extractFinalThinkingTokens,
  extractStepThinkingTokens,
  filterSteps,
  isFailureContent,
  mergeSteps,
  parseObservation,
  redactSecrets,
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

describe("missing tool results", () => {
  const call = (id: string) => ({ tool_call_id: id, function_name: "bash", arguments: {} });

  it("skips a flagged result while keeping a real empty result", () => {
    const run = deriveRun(
      trajectoryOf([
        step({
          step_id: 1,
          tool_calls: [call("c1"), call("c2")],
          observation: {
            results: [
              { source_call_id: "c1", content: "[no output recorded]", extra: { tool_result_missing: true } },
              { source_call_id: "c2", content: "" },
            ],
          },
        }),
        step({
          step_id: 2,
          observation: {
            results: [{ source_call_id: "", content: "[no output recorded]", extra: { tool_result_missing: true } }],
          },
        }),
      ]),
    );
    const calls = run.steps[0].toolCalls;
    expect(calls[0]).toMatchObject({ result: null, failed: false });
    expect(calls[1]).toMatchObject({ result: "", failed: false });
    expect(run.steps[1].looseResults).toEqual([]);
    expect(run.shape.failureSteps).toEqual([]);
    expect(run.tools).toEqual([{ name: "bash", calls: 2, failures: 0 }]);
  });

  it("marks a keyed result failed from tool_result_is_error alone", () => {
    const run = deriveRun(
      trajectoryOf([
        step({
          step_id: 1,
          tool_calls: [call("c1")],
          observation: {
            results: [
              { source_call_id: "c1", content: "[exit_code] 3", extra: { tool_result_is_error: true } },
            ],
          },
        }),
      ]),
    );
    expect(run.steps[0].toolCalls[0]).toMatchObject({ result: "[exit_code] 3", failed: true });
    expect(run.shape.failureSteps).toEqual([1]);
    expect(run.tools).toEqual([{ name: "bash", calls: 1, failures: 1 }]);
  });

  it("marks a lone unkeyed result failed from tool_result_is_error alone", () => {
    const run = deriveRun(
      trajectoryOf([
        step({
          step_id: 1,
          tool_calls: [call("c1")],
          observation: {
            results: [
              { source_call_id: "", content: "[exit_code] 3", extra: { tool_result_is_error: true } },
            ],
          },
        }),
      ]),
    );
    expect(run.steps[0].toolCalls[0]).toMatchObject({ result: "[exit_code] 3", failed: true });
    expect(run.steps[0].looseResults).toEqual([]);
    expect(run.shape.failureSteps).toEqual([1]);
    expect(run.tools).toEqual([{ name: "bash", calls: 1, failures: 1 }]);
  });

  it("keeps a plain result with tool_result_is_error false ok and lets missing win", () => {
    const run = deriveRun(
      trajectoryOf([
        step({
          step_id: 1,
          tool_calls: [call("c1"), call("c2")],
          observation: {
            results: [
              { source_call_id: "c1", content: "[exit_code] 0", extra: { tool_result_is_error: false } },
              {
                source_call_id: "c2",
                content: "[no output recorded]",
                extra: { tool_result_missing: true, tool_result_is_error: true },
              },
            ],
          },
        }),
      ]),
    );
    expect(run.steps[0].toolCalls[0]).toMatchObject({ result: "[exit_code] 0", failed: false });
    expect(run.steps[0].toolCalls[1]).toMatchObject({ result: null, failed: false });
    expect(run.shape.failureSteps).toEqual([]);
    expect(run.tools).toEqual([{ name: "bash", calls: 2, failures: 0 }]);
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

  it("derives large trajectories without passing every timestamp as an argument", () => {
    const steps = Array.from({ length: 150_000 }, (_, i) => step({
      step_id: i + 1,
      timestamp: i === 149_999 ? "2026-10-12T12:00:00Z" : "2026-10-12T12:00:01Z",
    }));
    const run = deriveRun(trajectoryOf(steps));
    expect(run.summary.stepCount).toBe(150_000);
    expect(run.steps[0].elapsedMs).toBe(1_000);
    expect(run.steps.at(-1)?.elapsedMs).toBe(0);
    expect(run.summary.wallMs).toBe(1_000);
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

/* ─────────────────────────────────────────────────────────────────────────
   Regressions found by independent review
   ───────────────────────────────────────────────────────────────────────── */

describe("parseObservation never loses content", () => {
  it("reads a bare ARRAY of results", () => {
    // Previously: the string branch parsed this, recursed with an array, hit
    // the object branch's `.results` lookup, and returned [] — every tool
    // result on the step silently vanished and the UI said "no result
    // recorded", inventing an absence.
    expect(parseObservation('[{"source_call_id":"a","content":"hello"}]')).toEqual([
      { source_call_id: "a", content: "hello" },
    ]);
    expect(parseObservation([{ source_call_id: "a", content: "hello" }] as never)).toEqual([
      { source_call_id: "a", content: "hello" },
    ]);
  });

  it("reads an array of plain strings", () => {
    expect(parseObservation('["one","two"]')).toEqual([
      { source_call_id: "", content: "one" },
      { source_call_id: "", content: "two" },
    ]);
  });

  it("defaults a missing source_call_id rather than dropping the result", () => {
    expect(parseObservation('[{"content":"orphan"}]')).toEqual([
      { source_call_id: "", content: "orphan" },
    ]);
  });

  it("preserves the raw text for a shape it does not recognise", () => {
    const weird = '[1,2,3]';
    expect(parseObservation(weird)).toEqual([{ source_call_id: "", content: weird }]);

    const nested = '{"results":{"not":"a list"}}';
    expect(parseObservation(nested)).toEqual([{ source_call_id: "", content: nested }]);
  });

  it("surfaces an array observation through deriveRun as a real result", () => {
    const run = deriveRun(
      trajectoryOf([
        step({
          step_id: 1,
          tool_calls: [{ tool_call_id: "c1", function_name: "ls", arguments: {} }],
          observation: '[{"source_call_id":"c1","content":"no such file or directory"}]' as never,
        }),
      ]),
    );
    expect(run.steps[0].toolCalls[0].result).toBe("no such file or directory");
    expect(run.steps[0].hasFailure).toBe(true);
  });
});

describe("credential evidence is derived from the single scrub pass", () => {
  it("does not pass Array.some indexes as exact-secret collections", () => {
    const run = deriveRun(
      trajectoryOf([
        step({
          step_id: 1,
          observation: {
            results: [
              { source_call_id: "", content: "ordinary output" },
              { source_call_id: "", content: "still ordinary" },
            ],
          },
        }),
      ]),
    );
    expect(run.steps[0].redacted).toBe(false);
    expect(run.steps[0].looseResults).toEqual(["ordinary output", "still ordinary"]);
  });

  it("does not badge empty credential fields or model token-count configuration", () => {
    const run = deriveRun(
      trajectoryOf([
        step({
          step_id: 1,
          tool_calls: [
            {
              tool_call_id: "call-safe",
              function_name: "configure",
              arguments: { refreshToken: "", eos_token: "</s>", token_count: 101 },
            },
          ],
        }),
      ]),
    );
    expect(run.steps[0].toolCalls[0].redacted).toBe(false);
    expect(run.steps[0].redacted).toBe(false);
  });

  it("handles a large trajectory without rescanning raw arguments and observations", () => {
    const large = "ordinary diagnostic output ".repeat(1_000);
    const steps = Array.from({ length: 100 }, (_, index) =>
      step({
        step_id: index + 1,
        message: large,
        tool_calls: [
          { tool_call_id: `call-${index}`, function_name: "read", arguments: { text: large } },
        ],
        observation: {
          results: [{ source_call_id: `call-${index}`, content: large }],
        },
      }),
    );
    const run = deriveRun(trajectoryOf(steps));
    expect(run.steps).toHaveLength(100);
    expect(run.steps.every((item) => !item.redacted)).toBe(true);
  });
});

describe("gapBeforeMs vs durationMs", () => {
  const at = (seconds: number) => new Date(Date.UTC(2026, 7, 17, 12, 0, seconds)).toISOString();

  it("reports the silence before a step separately from the pause after it", () => {
    const run = deriveRun(
      trajectoryOf([
        step({ step_id: 1, timestamp: at(0) }),
        step({ step_id: 2, timestamp: at(90) }),
        step({ step_id: 3, timestamp: at(91) }),
      ]),
    );
    expect(run.steps.map((s) => s.gapBeforeMs)).toEqual([null, 90_000, 1000]);
    expect(run.steps.map((s) => s.durationMs)).toEqual([90_000, 1000, null]);
  });

  it("gives a stalled step the gap that made it a stall", () => {
    // The label used `durationMs`, so a step preceded by 90s and followed by
    // 1s read "stalled 1s" while the strip and header counted it as a stall.
    const run = deriveRun(
      trajectoryOf([
        step({ step_id: 1, timestamp: at(0) }),
        step({ step_id: 2, timestamp: at(1) }),
        step({ step_id: 3, timestamp: at(2) }),
        step({ step_id: 4, timestamp: at(92) }),
        step({ step_id: 5, timestamp: at(93) }),
      ]),
    );
    const stalled = run.steps.find((s) => s.isStall);
    expect(stalled?.stepId).toBe(4);
    expect(stalled?.gapBeforeMs).toBe(90_000);
    expect(stalled?.durationMs).toBe(1000);
  });

  it("still labels a stall on the final step, which has no duration", () => {
    const run = deriveRun(
      trajectoryOf([
        step({ step_id: 1, timestamp: at(0) }),
        step({ step_id: 2, timestamp: at(1) }),
        step({ step_id: 3, timestamp: at(2) }),
        step({ step_id: 4, timestamp: at(92) }),
      ]),
    );
    const last = run.steps[3];
    expect(last.isStall).toBe(true);
    expect(last.durationMs).toBeNull();
    expect(last.gapBeforeMs).toBe(90_000);
  });
});

describe("credential redaction (SPEC §8.4j)", () => {
  it("redacts by shape across the vendor formats", () => {
    const cases: readonly [string, string][] = [
      [`sk-ant-api03-${"A".repeat(40)}`, "anthropic-api-key"],
      [`sk-${"B".repeat(40)}`, "openai-api-key"],
      [`ghp_${"c".repeat(36)}`, "github-token"],
      [`hf_${"Kq3Zr8Tn".repeat(5)}`, "huggingface-token"],
      ["AKIAIOSFODNN7EXAMPLE", "aws-access-key"],
      [`AIza${"D".repeat(35)}`, "google-api-key"],
      [`xoxb-${"1".repeat(24)}`, "slack-token"],
      [`eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.${"e".repeat(30)}`, "oauth-jwt"],
      [`Bearer ${"f".repeat(40)}`, "bearer"],
      [
        `-----BEGIN PRIVATE KEY-----\n${"g".repeat(40)}\n-----END PRIVATE KEY-----`,
        "private-key",
      ],
    ];
    for (const [secret, kind] of cases) {
      const out = redactSecrets(`token=${secret} rest`);
      expect(out).toContain(`«redacted:${kind}»`);
      expect(out).not.toContain(secret);
      expect(containsSecret(secret)).toBe(true);
    }
  });

  it("refuses to touch short or ordinary text — the Harbor scrubber's bug", () => {
    // Harbor's scrubber string-replaces the credential VALUE everywhere, so a
    // secret of "1" corrupts every artifact containing that digit. Shape
    // matching cannot do that, and this asserts it does not.
    for (const safe of ["1", "sk-", "AKIA", "Bearer x", "the total is 1 item", "path/to/file"]) {
      expect(redactSecrets(safe)).toBe(safe);
      expect(containsSecret(safe)).toBe(false);
    }
  });

  it("redacts se-api-key across placements while keeping safe prefixes readable", () => {
    const key = ["ge", "sk", "0123456789ab"].join("-") + "." + "aB3_-".repeat(8) + "xyz";
    const placements: readonly [string, string][] = [
      [key, "«redacted:se-api-key»"],
      [`found ${key} in notes`, "found «redacted:se-api-key» in notes"],
      [`SE_API_KEY=${key}`, "SE_API_KEY=«redacted:se-api-key»"],
      [`     1\u2192${key}`, "     1\u2192«redacted:se-api-key»"],
    ];
    for (const [raw, expected] of placements) {
      const out = redactSecrets(raw);
      expect(out.includes(key)).toBe(false);
      expect(out === expected).toBe(true);
    }
    expect(containsSecret(key)).toBe(true);
    for (const safe of [
      "ge-sk-0123456789ab",
      "ge-sk-anthropic",
      "ge-sk-cred-1",
      "ge-sk-cred-0123456789ab",
    ]) {
      expect(redactSecrets(safe)).toBe(safe);
      expect(containsSecret(safe)).toBe(false);
    }
  });

  it("redacts a credential out of tool-call arguments, however deeply nested", () => {
    const secret = `sk-ant-api03-${"Z".repeat(40)}`;
    const run = deriveRun(
      trajectoryOf([
        step({
          step_id: 1,
          message: `exporting ${secret}`,
          tool_calls: [
            {
              tool_call_id: "c1",
              function_name: "bash",
              arguments: { env: { headers: [`Authorization: ${secret}`] } },
            },
          ],
          observation: { results: [{ source_call_id: "c1", content: `echo ${secret}` }] },
        }),
      ]),
    );

    const serialised = JSON.stringify(run.steps[0]);
    expect(serialised).not.toContain(secret);
    expect(run.steps[0].message).toContain("«redacted:anthropic-api-key»");
    expect(run.steps[0].toolCalls[0].result).toContain("«redacted:anthropic-api-key»");
    expect(run.steps[0].redacted).toBe(true);
    expect(run.steps[0].toolCalls[0].redacted).toBe(true);
  });

  it("leaves a clean step unmarked", () => {
    const run = deriveRun(CODEX.trajectory);
    expect(run.steps.every((s) => s.redacted)).toBe(false);
  });

  it("does not let redaction fabricate a loop", () => {
    // Signatures come from the RAW arguments. Two calls differing only in
    // their token are different calls; collapsing them would invent a repeat.
    const call = (token: string) => ({
      tool_call_id: `c-${token.slice(-3)}`,
      function_name: "post",
      arguments: { auth: `sk-ant-api03-${token}` },
    });
    const run = deriveRun(
      trajectoryOf([
        step({ step_id: 1, tool_calls: [call("A".repeat(40))] }),
        step({ step_id: 2, tool_calls: [call("B".repeat(40))] }),
      ]),
    );
    expect(run.shape.repeatSteps).toEqual([]);
  });
});

describe("unkeyed observations", () => {
  const call = { tool_call_id: "c1", function_name: "ls", arguments: {} };

  it("attributes a lone unkeyed result to the lone call", () => {
    const run = deriveRun(
      trajectoryOf([step({ step_id: 1, tool_calls: [call], observation: "plain output" })]),
    );
    expect(run.steps[0].toolCalls[0].result).toBe("plain output");
    expect(run.steps[0].looseResults).toEqual([]);
  });

  it("refuses to guess when two calls share one unkeyed result", () => {
    const run = deriveRun(
      trajectoryOf([
        step({
          step_id: 1,
          tool_calls: [call, { tool_call_id: "c2", function_name: "cat", arguments: {} }],
          observation: "which call was this?",
        }),
      ]),
    );
    expect(run.steps[0].toolCalls.every((c) => c.result === null)).toBe(true);
    expect(run.steps[0].looseResults).toEqual(["which call was this?"]);
  });

  it("does not override a keyed result with a loose one", () => {
    const run = deriveRun(
      trajectoryOf([
        step({
          step_id: 1,
          tool_calls: [call],
          observation: { results: [{ source_call_id: "c1", content: "keyed" }] },
        }),
      ]),
    );
    expect(run.steps[0].toolCalls[0].result).toBe("keyed");
  });

  it("keeps a loose result on a step with no calls at all", () => {
    const run = deriveRun(trajectoryOf([step({ step_id: 1, observation: "orphan output" })]));
    expect(run.steps[0].looseResults).toEqual(["orphan output"]);
  });
});

it("keeps usage coverage and parallel trajectory boundaries in combined playback", () => {
  const derived = deriveRun({ schema_version: "ATIF-v1.7", agent: { name: "codex" }, extra: { _ge_retained_metrics: { total_trajectories: 2, observed_trajectories: 2, known_prompt_tokens: 10, prompt_tokens_covered_trajectories: 1 } }, final_metrics: null, steps: [
    { step_id: 1, source: "agent", timestamp: "2026-10-12T12:00:00Z", extra: { trajectory_name: "first" }, metrics: { cost_usd: 0.1 } },
    { step_id: 2, source: "agent", timestamp: "2026-10-12T12:05:00Z", extra: { trajectory_name: "second" } },
  ] });
  expect(derived.summary.promptTokens).toBeNull();
  expect(derived.summary.costUsd).toBeNull();
  expect(derived.summary.retainedMetrics?.prompt_tokens_covered_trajectories).toBe(1);
  expect(derived.steps[0]?.durationMs).toBeNull();
  expect(derived.steps[1]?.gapBeforeMs).toBeNull();
  expect(derived.steps[1]?.isStall).toBe(false);
});

describe("thinking token extraction", () => {
  it("extracts thinking tokens across harness schemas including real Claude Code sample", () => {
    expect(extractStepThinkingTokens(CLAUDE.trajectory.steps[1]?.metrics)).toBe(43);
    expect(
      extractStepThinkingTokens({
        extra: { completion_tokens_details: { reasoning_tokens: 120 } },
      }),
    ).toBe(120);
    expect(extractStepThinkingTokens({ extra: { reasoning_output_tokens: 190 } })).toBe(190);
    expect(extractStepThinkingTokens({ extra: { reasoning_tokens: 85 } })).toBe(85);
    expect(extractStepThinkingTokens({ extra: { thoughts_tokens: 64 } })).toBe(64);
    expect(extractStepThinkingTokens({ extra: { thoughts_token_count: 32 } })).toBeNull();
    expect(extractStepThinkingTokens({ extra: { reasoning_tokens: 0 } })).toBe(0);
    expect(extractStepThinkingTokens({ prompt_tokens: 100, completion_tokens: 20 })).toBeNull();
    expect(extractStepThinkingTokens({ extra: { reasoning_tokens: true } })).toBeNull();
    expect(extractStepThinkingTokens({ extra: { reasoning_tokens: -5 } })).toBeNull();
    expect(extractStepThinkingTokens({ extra: { reasoning_tokens: 43.9 } })).toBeNull();
    expect(
      extractStepThinkingTokens({ extra: { output_tokens_details: { thinking_tokens: 43.9 }, reasoning_output_tokens: 40 } }),
    ).toBe(40);
  });

  it("gives no unsealed total when any agent turn leaves its count out", () => {
    // mimo's real trajectory: turns 1 and 2 report reasoning, turn 3 reports none.
    const steps: AtifStep[] = [
      { step_id: 1, source: "agent", metrics: { prompt_tokens: 27946, completion_tokens: 87, extra: { reasoning_tokens: 29 } } },
      { step_id: 2, source: "agent", metrics: { prompt_tokens: 28067, completion_tokens: 91, extra: { reasoning_tokens: 32 } } },
      { step_id: 3, source: "agent", metrics: { prompt_tokens: 28212, completion_tokens: 54 } },
    ];
    expect(
      extractFinalThinkingTokens({ schema_version: "ATIF-v1.7", agent: { name: "mimo" }, steps }, steps),
    ).toEqual({ total: null, sealed: false });
  });

  it("rejects counts and sums past the largest exact integer instead of showing a rounded total", () => {
    const largest = Number.MAX_SAFE_INTEGER;
    expect(extractStepThinkingTokens({ extra: { reasoning_tokens: largest } })).toBe(largest);
    expect(extractStepThinkingTokens({ extra: { reasoning_tokens: largest + 1 } })).toBeNull();
    expect(extractStepThinkingTokens({ extra: { reasoning_tokens: 1e20 } })).toBeNull();

    const half: AtifStep[] = [
      { step_id: 1, source: "agent", metrics: { extra: { reasoning_tokens: 2 ** 52 } } },
      { step_id: 2, source: "agent", metrics: { extra: { reasoning_tokens: 2 ** 52 } } },
    ];
    expect(
      extractFinalThinkingTokens({ schema_version: "ATIF-v1.7", agent: { name: "mimo" }, steps: half }, half),
    ).toEqual({ total: null, sealed: false });

    const step = { step_id: 1, source: "agent", metrics: { extra: { reasoning_output_tokens: 100 } } } as const;
    expect(
      extractFinalThinkingTokens(
        { schema_version: "ATIF-v1.7", agent: { name: "codex" }, final_metrics: { extra: { total_reasoning_tokens: largest + 1 } }, steps: [step] },
        [step],
      ),
    ).toEqual({ total: 100, sealed: false });
  });

  it("prefers sealed final_metrics totals over step sums and skips copied context steps", () => {
    const sealed = extractFinalThinkingTokens(
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "codex" },
        final_metrics: { extra: { total_reasoning_tokens: 900 } },
        steps: [
          { step_id: 1, source: "agent", metrics: { extra: { reasoning_output_tokens: 100 } } },
        ],
      },
      [{ step_id: 1, source: "agent", metrics: { extra: { reasoning_output_tokens: 100 } } }],
    );
    expect(sealed).toEqual({ total: 900, sealed: true });

    // Codex seals `reasoning_output_tokens`; a turn without a count still yields that total.
    const bare = { step_id: 1, source: "agent", metrics: {} } as const;
    const alias = extractFinalThinkingTokens(
      { schema_version: "ATIF-v1.7", agent: { name: "codex" }, final_metrics: { extra: { reasoning_output_tokens: 900 } }, steps: [bare] },
      [bare],
    );
    expect(alias).toEqual({ total: 900, sealed: true });

    const step ={ step_id: 1, source: "agent", metrics: { extra: { reasoning_output_tokens: 100 } } } as const;
    const unknownKey = extractFinalThinkingTokens(
      { schema_version: "ATIF-v1.7", agent: { name: "codex" }, final_metrics: { extra: { total_thinking_tokens: 900 } }, steps: [step] },
      [step],
    );
    expect(unknownKey).toEqual({ total: 100, sealed: false });

    const steps: AtifStep[] = [
      { step_id: 1, source: "agent", metrics: { extra: { output_tokens_details: { thinking_tokens: 40 } } } },
      { step_id: 2, source: "agent", is_copied_context: true, metrics: { extra: { output_tokens_details: { thinking_tokens: 999 } } } } as AtifStep,
      { step_id: 3, source: "agent", metrics: { extra: { output_tokens_details: { thinking_tokens: 60 } } } },
    ];
    expect(
      extractFinalThinkingTokens(
        { schema_version: "ATIF-v1.7", agent: { name: "claude-code" }, steps },
        steps,
      ),
    ).toEqual({ total: 100, sealed: false });

    const none: AtifStep[] = [{ step_id: 1, source: "agent", metrics: { prompt_tokens: 10, completion_tokens: 5 } }];
    expect(
      extractFinalThinkingTokens(
        { schema_version: "ATIF-v1.7", agent: { name: "claude-code" }, steps: none },
        none,
      ),
    ).toEqual({ total: null, sealed: false });
  });
});

describe("a step's thinking", () => {
  it("is masked, marks the step redacted and is searched", () => {
    const secret = `sk-ant-api03-${"A".repeat(40)}`;
    const run = deriveRun(
      trajectoryOf([step({ step_id: 1, reasoning_content: `use ${secret} for the ledger` })]),
    );

    expect(run.steps[0].reasoning).toContain("«redacted:anthropic-api-key»");
    expect(run.steps[0].reasoning).not.toContain(secret);
    expect(run.steps[0].redacted).toBe(true);
    expect(filterSteps(run.steps, { query: "ledger" })).toHaveLength(1);
  });
});

/* ── telling ATIF v1 and v2 apart ─────────────────────────────────────────── */

const V2_META = { type: "meta", meta: { schema_version: "ATIF-v2.0", document_type: "trajectories" } };
const V2_EVENTS_META = { type: "meta", meta: { schema_version: "ATIF-v2.0", document_type: "events" } };

/** Records as a v2 file holds them, one JSON object a line. */
const ndjson = (...records: readonly unknown[]) => records.map((record) => JSON.stringify(record)).join("\n") + "\n";

describe("detectAtifFormat", () => {
  const event = { type: "event", trajectory_id: "t", event: { event_id: "e1", timestamp: "2027-01-02T00:00:00Z" } };

  it("tells v1, v2 trajectories and v2 events apart from line 1", () => {
    expect(detectAtifFormat(JSON.stringify(CODEX.trajectory))).toEqual({ format: "v1", schemaVersion: "ATIF-v1.7" });
    expect(detectAtifFormat(ndjson(V2_META))).toEqual({ format: "v2-trajectories", schemaVersion: "ATIF-v2.0" });
    expect(detectAtifFormat(ndjson(V2_EVENTS_META, event))).toEqual({ format: "v2-events", schemaVersion: "ATIF-v2.0" });
  });

  it("reads past a byte order mark, and a v1 file whose first line is not whole JSON", () => {
    expect(detectAtifFormat(`\uFEFF${ndjson(V2_META).replaceAll("\n", "\r\n")}`).format).toBe("v2-trajectories");
    expect(detectAtifFormat(JSON.stringify(CLAUDE.trajectory, null, 2)).format).toBe("v1");
    expect(detectAtifFormat(JSON.stringify({ agent: { name: "a" }, steps: [] }))).toEqual({ format: "v1", schemaVersion: null });
  });

  it("takes an ATIF-v1 version on line 1 as v1, as the SDK does, whatever follows or its type", () => {
    const line = { schema_version: "ATIF-v1.7", steps: [] };
    expect(detectAtifFormat(ndjson(line, line))).toEqual({ format: "v1", schemaVersion: "ATIF-v1.7" });
    expect(detectAtifFormat(ndjson({ ...line, type: "event" }))).toEqual({ format: "v1", schemaVersion: "ATIF-v1.7" });
  });

  it("takes a stream with no header for events", () => {
    expect(detectAtifFormat(ndjson(event))).toEqual({ format: "v2-events", schemaVersion: null });
  });

  it("refuses what it cannot read, and says why", () => {
    /** Why *text* is refused, or the format it was taken for. */
    const reasonOf = (text: string) => {
      const found = detectAtifFormat(text);
      return found.format === null ? found.reason : found.format;
    };
    expect(reasonOf("")).toMatch(/empty/);
    expect(reasonOf("not json")).toMatch(/not JSON/);
    expect(reasonOf(JSON.stringify(V2_META, null, 2))).toMatch(/one record on each line/);
    expect(reasonOf(ndjson({ type: "meta", meta: { schema_version: "ATIF-v3.0", document_type: "events" } }))).toMatch(/ATIF-v3\.0/);
    expect(reasonOf(ndjson({ type: "meta", meta: { schema_version: "ATIF-v2.0", document_type: "other" } }))).toMatch(/other/);
    expect(reasonOf(JSON.stringify({ hello: 1 }))).toMatch(/not an ATIF document/);
  });
});

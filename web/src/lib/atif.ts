/**
 * ATIF → view model. Pure, synchronous, and the only place trajectory shape
 * is interpreted (SPEC §8.4i, D21).
 *
 * The viewer is a renderer of this module's output and nothing else. That
 * split is deliberate: "where did the run loop, stall, or go wrong" is a
 * question about data, so it is answered in a function that can be tested
 * against real trajectories, not inside a component where the only available
 * assertion is what the DOM happened to contain.
 *
 * Two agents' real artifacts drive every normalisation here. See
 * `contracts/atif.ts` for the specific divergences.
 */

import type {
  AtifObservation,
  AtifObservationResult,
  AtifSource,
  AtifStep,
  AtifToolCall,
  AtifTrajectory,
} from "@/contracts/atif";

/* ─────────────────────────────────────────────────────────────────────────
   Observation normalisation
   ───────────────────────────────────────────────────────────────────────── */

/**
 * Both real encodings of `observation`, flattened to one array.
 *
 * codex emits `{results: [...]}`; claude-code emits that same object encoded
 * as a JSON string. A string that does not parse is not an error — it is an
 * agent reporting a free-text observation — so it comes back as a single
 * unkeyed result rather than being dropped.
 */
export function parseObservation(
  observation: AtifObservation | undefined,
): readonly AtifObservationResult[] {
  if (observation == null) return [];

  if (typeof observation === "string") {
    const text = observation.trim();
    if (text === "") return [];
    if (text.startsWith("{") || text.startsWith("[")) {
      try {
        return parseObservation(JSON.parse(text) as AtifObservation);
      } catch {
        // Fall through: unparseable JSON-looking text is still an observation.
      }
    }
    return [{ source_call_id: "", content: observation }];
  }

  return observation.results ?? [];
}

/* ─────────────────────────────────────────────────────────────────────────
   Failure signals
   ───────────────────────────────────────────────────────────────────────── */

/**
 * Substrings that mark a tool result as having failed.
 *
 * Exported because this is a *heuristic* and heuristics belong where they can
 * be read, argued with, and tested. It is deliberately narrow: every entry is
 * an unambiguous machine-emitted failure marker observed in the real corpus or
 * produced by a POSIX toolchain. It is not sentiment analysis over prose, and
 * a step flagged here is labelled a "signal" in the UI, never a verdict.
 */
export const FAILURE_MARKERS: readonly string[] = [
  "[not found:",
  "no such file",
  "command not found",
  "permission denied",
  "traceback (most recent call last)",
  "is not a directory",
  "connection refused",
  "operation not permitted",
  '"error":',
  "'error':",
];

export function isFailureContent(content: string): boolean {
  const lowered = content.toLowerCase();
  return FAILURE_MARKERS.some((marker) => lowered.includes(marker));
}

/* ─────────────────────────────────────────────────────────────────────────
   Call signatures — the loop detector's key
   ───────────────────────────────────────────────────────────────────────── */

/**
 * A stable identity for "the agent did this exact thing".
 *
 * Object keys are sorted so argument order cannot make two identical calls
 * look different; ids are excluded because every call has a fresh one and
 * including it would make the signature unique by construction, which is the
 * one thing a repeat detector must not be.
 */
export function callSignature(call: AtifToolCall): string {
  return `${call.function_name}(${stableStringify(call.arguments ?? {})})`;
}

function stableStringify(value: unknown): string {
  if (value === null || typeof value !== "object") return JSON.stringify(value) ?? "null";
  if (Array.isArray(value)) return `[${value.map(stableStringify).join(",")}]`;
  const entries = Object.entries(value as Record<string, unknown>).sort(([a], [b]) =>
    a < b ? -1 : a > b ? 1 : 0,
  );
  return `{${entries.map(([k, v]) => `${JSON.stringify(k)}:${stableStringify(v)}`).join(",")}}`;
}

/* ─────────────────────────────────────────────────────────────────────────
   The derived model
   ───────────────────────────────────────────────────────────────────────── */

export interface DerivedToolCall {
  readonly id: string;
  readonly name: string;
  readonly args: Readonly<Record<string, unknown>>;
  /** The observation keyed to this call, when the agent reported one. */
  readonly result: string | null;
  readonly failed: boolean;
  readonly signature: string;
  /** 1 on first occurrence, 2 on the first repeat, and so on. */
  readonly occurrence: number;
}

export interface DerivedStep {
  readonly stepId: number;
  readonly source: AtifSource;
  readonly timestamp: string | null;
  readonly message: string;
  readonly modelName: string | null;
  readonly toolCalls: readonly DerivedToolCall[];
  /** Observations that named no call — free-text or unkeyed results. */
  readonly looseResults: readonly string[];
  /** ms since the run's first timestamped step. `null` when untimed. */
  readonly elapsedMs: number | null;
  /** ms this step occupied, i.e. until the next one. `null` for the last. */
  readonly durationMs: number | null;
  readonly promptTokens: number | null;
  readonly completionTokens: number | null;
  readonly cachedTokens: number | null;
  readonly costUsd: number | null;
  /** Running cost through this step. `null` when the agent omits per-step cost. */
  readonly cumulativeCostUsd: number | null;
  /** Any tool result on this step matched `FAILURE_MARKERS`. */
  readonly hasFailure: boolean;
  /** Every tool call on this step had been made before, identically. */
  readonly isRepeat: boolean;
  /** Unusually long pause *before* this step. See `deriveRun`. */
  readonly isStall: boolean;
}

export interface ToolUsage {
  readonly name: string;
  readonly calls: number;
  readonly failures: number;
}

export interface RunShape {
  /** Step ids whose tool calls were all repeats of earlier identical calls. */
  readonly repeatSteps: readonly number[];
  /** Step ids preceded by an outlier gap. */
  readonly stallSteps: readonly number[];
  /** Step ids carrying at least one failing tool result. */
  readonly failureSteps: readonly number[];
  /** The gap threshold used, in ms — surfaced so the UI can explain itself. */
  readonly stallThresholdMs: number | null;
  /** Longest run of consecutive repeat steps. 0 when nothing repeated. */
  readonly longestRepeatStreak: number;
}

export interface RunSummary {
  readonly agent: string;
  readonly agentVersion: string | null;
  readonly model: string | null;
  readonly schemaVersion: string;
  readonly sessionId: string | null;
  readonly stepCount: number;
  readonly toolCallCount: number;
  readonly wallMs: number | null;
  readonly startedAt: string | null;
  readonly finishedAt: string | null;
  readonly promptTokens: number | null;
  readonly completionTokens: number | null;
  readonly cachedTokens: number | null;
  readonly costUsd: number | null;
  /**
   * Whether cost can be attributed to individual steps. False for agents that
   * only report a run total — the live meter still works, the per-step column
   * does not, and the UI must not draw a zero where there is no number.
   */
  readonly costKnownPerStep: boolean;
  /** True once `final_metrics` is present, i.e. the trial finished. */
  readonly complete: boolean;
}

export interface DerivedRun {
  readonly summary: RunSummary;
  readonly steps: readonly DerivedStep[];
  readonly shape: RunShape;
  readonly tools: readonly ToolUsage[];
}

/** Gaps at or above this are always stalls, however slow the run is overall. */
export const STALL_FLOOR_MS = 15_000;
/** …and so is any gap this many times the run's median gap. */
export const STALL_MEDIAN_FACTOR = 3;

function ms(timestamp: string | null | undefined): number | null {
  if (!timestamp) return null;
  const parsed = Date.parse(timestamp);
  return Number.isNaN(parsed) ? null : parsed;
}

function median(values: readonly number[]): number | null {
  if (values.length === 0) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const mid = sorted.length >> 1;
  return sorted.length % 2 === 1 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

/**
 * Turn a trajectory into everything the viewer renders.
 *
 * Steps are sorted by `step_id` rather than trusted in file order, because the
 * live path appends whatever SSE delivers and a reconnect can interleave.
 * Sorting here means the viewer never has to care.
 */
export function deriveRun(trajectory: AtifTrajectory): DerivedRun {
  const raw = [...(trajectory.steps ?? [])].sort((a, b) => a.step_id - b.step_id);

  const times = raw.map((s) => ms(s.timestamp));
  const firstTime = times.find((t) => t !== null) ?? null;

  // Gaps between consecutive *timed* steps, used only to size the threshold.
  const gaps: number[] = [];
  for (let i = 1; i < times.length; i += 1) {
    const previous = times[i - 1];
    const current = times[i];
    if (previous !== null && current !== null) gaps.push(current - previous);
  }
  const medianGap = median(gaps);
  const stallThresholdMs =
    medianGap === null ? null : Math.max(STALL_FLOOR_MS, medianGap * STALL_MEDIAN_FACTOR);

  const seen = new Map<string, number>();
  const toolStats = new Map<string, { calls: number; failures: number }>();

  let running = 0;
  let anyStepCost = false;

  const steps: DerivedStep[] = raw.map((step, index) => {
    const results = parseObservation(step.observation);
    const byCall = new Map<string, string>();
    const loose: string[] = [];
    for (const result of results) {
      if (result.source_call_id) byCall.set(result.source_call_id, result.content);
      else loose.push(result.content);
    }

    const toolCalls: DerivedToolCall[] = (step.tool_calls ?? []).map((call) => {
      const signature = callSignature(call);
      const occurrence = (seen.get(signature) ?? 0) + 1;
      seen.set(signature, occurrence);

      const result = byCall.get(call.tool_call_id) ?? null;
      const failed = result !== null && isFailureContent(result);

      const stat = toolStats.get(call.function_name) ?? { calls: 0, failures: 0 };
      stat.calls += 1;
      if (failed) stat.failures += 1;
      toolStats.set(call.function_name, stat);

      return {
        id: call.tool_call_id,
        name: call.function_name,
        args: call.arguments ?? {},
        result,
        failed,
        signature,
        occurrence,
      };
    });

    const cost = step.metrics?.cost_usd ?? null;
    if (cost !== null) {
      anyStepCost = true;
      running += cost;
    }

    const time = times[index];
    const next = times[index + 1] ?? null;
    const previous = index > 0 ? times[index - 1] : null;
    const gap = previous !== null && time !== null ? time - previous : null;

    return {
      stepId: step.step_id,
      source: step.source,
      timestamp: step.timestamp ?? null,
      message: step.message ?? "",
      modelName: step.model_name ?? null,
      toolCalls,
      looseResults: loose,
      elapsedMs: time !== null && firstTime !== null ? time - firstTime : null,
      durationMs: time !== null && next !== null ? next - time : null,
      promptTokens: step.metrics?.prompt_tokens ?? null,
      completionTokens: step.metrics?.completion_tokens ?? null,
      cachedTokens: step.metrics?.cached_tokens ?? null,
      costUsd: cost,
      cumulativeCostUsd: anyStepCost ? running : null,
      hasFailure: toolCalls.some((c) => c.failed),
      // A step with no tool calls cannot be a repeat: `every` over an empty
      // list is vacuously true, which would flag every prose-only step.
      isRepeat: toolCalls.length > 0 && toolCalls.every((c) => c.occurrence > 1),
      isStall: stallThresholdMs !== null && gap !== null && gap >= stallThresholdMs,
    };
  });

  const repeatSteps = steps.filter((s) => s.isRepeat).map((s) => s.stepId);

  let streak = 0;
  let longestRepeatStreak = 0;
  for (const step of steps) {
    streak = step.isRepeat ? streak + 1 : 0;
    if (streak > longestRepeatStreak) longestRepeatStreak = streak;
  }

  const timed = times.filter((t): t is number => t !== null);
  const lastTimestamp = [...raw].reverse().find((s) => s.timestamp)?.timestamp ?? null;
  const metrics = trajectory.final_metrics ?? null;

  return {
    summary: {
      agent: trajectory.agent?.name ?? "unknown",
      agentVersion: trajectory.agent?.version ?? null,
      model: trajectory.agent?.model_name ?? null,
      schemaVersion: trajectory.schema_version,
      sessionId: trajectory.session_id ?? null,
      stepCount: steps.length,
      toolCallCount: steps.reduce((n, s) => n + s.toolCalls.length, 0),
      wallMs: timed.length > 1 ? Math.max(...timed) - Math.min(...timed) : null,
      startedAt: raw.find((s) => s.timestamp)?.timestamp ?? null,
      finishedAt: lastTimestamp,
      promptTokens: metrics?.total_prompt_tokens ?? null,
      completionTokens: metrics?.total_completion_tokens ?? null,
      cachedTokens: metrics?.total_cached_tokens ?? null,
      // Prefer the agent's own total; fall back to the per-step sum so a
      // still-running trial shows a meter instead of a dash.
      costUsd: metrics?.total_cost_usd ?? (anyStepCost ? running : null),
      costKnownPerStep: anyStepCost,
      complete: metrics !== null,
    },
    steps,
    shape: {
      repeatSteps,
      stallSteps: steps.filter((s) => s.isStall).map((s) => s.stepId),
      failureSteps: steps.filter((s) => s.hasFailure).map((s) => s.stepId),
      stallThresholdMs,
      longestRepeatStreak,
    },
    tools: [...toolStats.entries()]
      .map(([name, stat]) => ({ name, ...stat }))
      .sort((a, b) => b.calls - a.calls || a.name.localeCompare(b.name)),
  };
}

/* ─────────────────────────────────────────────────────────────────────────
   Filtering — the viewer's controls, as data
   ───────────────────────────────────────────────────────────────────────── */

export interface StepFilter {
  /** Sources to keep. Empty means every source. */
  readonly sources?: readonly AtifSource[];
  /** Tool name to keep. Steps calling nothing else are dropped. */
  readonly tool?: string | null;
  readonly onlyFailures?: boolean;
  readonly onlyRepeats?: boolean;
  /** Case-insensitive match over the message, tool names, args, and results. */
  readonly query?: string;
}

function stepHaystack(step: DerivedStep): string {
  return [
    step.message,
    ...step.toolCalls.flatMap((c) => [c.name, JSON.stringify(c.args), c.result ?? ""]),
    ...step.looseResults,
  ]
    .join("\n")
    .toLowerCase();
}

/**
 * Filters are conjunctive, and an empty filter is the identity.
 *
 * Kept out of the component because "which steps are showing" is the state a
 * reader of a 120-tool-call run actually depends on, and it should be provable
 * without rendering anything.
 */
export function filterSteps(
  steps: readonly DerivedStep[],
  filter: StepFilter,
): readonly DerivedStep[] {
  const query = filter.query?.trim().toLowerCase() ?? "";

  return steps.filter((step) => {
    if (filter.sources && filter.sources.length > 0 && !filter.sources.includes(step.source)) {
      return false;
    }
    if (filter.tool && !step.toolCalls.some((c) => c.name === filter.tool)) return false;
    if (filter.onlyFailures && !step.hasFailure) return false;
    if (filter.onlyRepeats && !step.isRepeat) return false;
    if (query !== "" && !stepHaystack(step).includes(query)) return false;
    return true;
  });
}

/* ─────────────────────────────────────────────────────────────────────────
   Live tailing (SPEC §8.4i step 1)
   ───────────────────────────────────────────────────────────────────────── */

/**
 * Merge appended steps into the ones already held, keyed on `step_id`.
 *
 * SPEC: "Steps carry `step_id` and `timestamp`, so ordering and dedupe are
 * free and a reconnect resumes from the last `step_id` rather than replaying."
 * This is that guarantee, made total: a redelivered step replaces its earlier
 * copy (the later payload is the more complete one — a step gains its
 * observation after its tool call is issued), and the result is always sorted.
 */
export function mergeSteps(
  existing: readonly AtifStep[],
  incoming: readonly AtifStep[],
): readonly AtifStep[] {
  if (incoming.length === 0) return existing;
  const byId = new Map(existing.map((s) => [s.step_id, s]));
  for (const step of incoming) byId.set(step.step_id, step);
  return [...byId.values()].sort((a, b) => a.step_id - b.step_id);
}

/** The cursor a reconnect resumes from. `null` before any step has landed. */
export function resumeCursor(steps: readonly AtifStep[]): number | null {
  return steps.reduce<number | null>(
    (max, s) => (max === null || s.step_id > max ? s.step_id : max),
    null,
  );
}

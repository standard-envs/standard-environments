import { retainedMetricsSchema, type RetainedMetrics } from "@/lib/retained-metrics";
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
  AtifStepMetrics,
  AtifToolCall,
  AtifTrajectory,
} from "@/contracts/atif";

/* ─────────────────────────────────────────────────────────────────────────
   Observation normalisation
   ───────────────────────────────────────────────────────────────────────── */

/** Result extra flag a reader sets for a call whose result never arrived. */
export const MISSING_RESULT_KEY = "tool_result_missing";
/** Result extra flag a reader sets when the tool reported failure. */
export const RESULT_ERROR_KEY = "tool_result_is_error";

/**
 * Both real encodings of `observation`, flattened to one array.
 *
 * codex emits `{results: [...]}`; claude-code emits that same object encoded
 * as a JSON string.
 *
 * The governing rule is that **content is never lost**. A shape this function
 * does not recognise falls back to preserving the raw text as one unkeyed
 * result, because a tool result the viewer cannot classify is still a tool
 * result the reader needs to see. An earlier version recursed on a parsed
 * *array* and returned `[]` from the object branch, silently discarding every
 * result on the step and reporting "no result recorded" — a viewer inventing
 * an absence is worse than one showing an ugly string.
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
        const recognised = fromParsed(JSON.parse(text));
        if (recognised !== null) return recognised;
      } catch {
        // Unparseable JSON-looking text — a truncated trajectory, typically.
      }
    }
    return [{ source_call_id: "", content: observation }];
  }

  return fromParsed(observation) ?? [];
}

/** `null` means "not a shape I recognise", which the caller turns into text. */
function fromParsed(value: unknown): readonly AtifObservationResult[] | null {
  if (value == null) return [];
  if (Array.isArray(value)) return fromList(value);
  if (typeof value === "object") {
    const results = (value as { results?: unknown }).results;
    // An object with no `results` genuinely carries no results; an object
    // whose `results` is not a list is a shape we do not understand.
    if (results === undefined) return [];
    return fromList(results);
  }
  return null;
}

function fromList(list: unknown): readonly AtifObservationResult[] | null {
  if (!Array.isArray(list)) return null;

  const out: AtifObservationResult[] = [];
  for (const item of list) {
    if (typeof item === "string") {
      out.push({ source_call_id: "", content: item });
      continue;
    }
    if (item && typeof item === "object") {
      const { source_call_id: id, content, extra: flags } = item as Record<string, unknown>;
      if (typeof content === "string") {
        const extra =
          flags !== null && typeof flags === "object" && !Array.isArray(flags)
            ? (flags as Readonly<Record<string, unknown>>)
            : undefined;
        out.push({
          source_call_id: typeof id === "string" ? id : "",
          content,
          ...(extra ? { extra } : {}),
        });
        continue;
      }
    }
    return null;
  }
  return out;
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
   Credential redaction (SPEC §8.4j)
   ───────────────────────────────────────────────────────────────────────── */

/**
 * Credential shapes, redacted before anything reaches the screen.
 *
 * SPEC §8.4j requires credentials be "scrubbed from all captured output" and
 * is specific about how: key on token **shape**, never on blind substring
 * replacement of a known value. Harbor's own scrubber does the latter, so a
 * credential whose value is `"1"` corrupts every artifact containing that
 * digit — the plugin documents exactly this. Shape matching cannot have that
 * failure mode.
 *
 * This is defence in depth, not the control. Credentials are supposed to be
 * injected as env vars and never persisted to a trajectory (§8.4j), so a
 * match here means something upstream already leaked. The viewer is the last
 * place that leak becomes visible to a human, so it is the last place worth
 * stopping it — and a task authored to `curl` an API with an inline key is an
 * ordinary way for one to land in `tool_calls.arguments`.
 *
 * Free-standing token patterns require a long vendor-specific tail. JSON
 * string leaves under a shared sensitive-key policy are masked whole even
 * when short; the structural key supplies the evidence that entropy cannot.
 */
export {
  CREDENTIAL_PATTERNS,
  redactArtifact,
  redactSecrets,
} from "./credential-patterns.mjs";

import {
  redactArtifact,
  redactSecrets,
} from "./credential-patterns.mjs";

/** True when redaction would change the text. For the "contains a credential" badge. */
export function containsSecret(text: string): boolean {
  // Keyed patterns consult the shared key policy in their replacement
  // callback, so testing the broad JSON-shaped regex directly would badge
  // every ordinary object field as a credential.
  return redactSecrets(text) !== text;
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
  // Hashed, not literal. The signature has to be computed from the RAW
  // arguments — redacting first would give two calls bearing different
  // tokens the same signature and invent a loop that never happened — but a
  // literal signature then carries the credential into a derived field that
  // ships to the client. A digest keeps the only property this needs (equal
  // iff the call is identical) and carries none of the value.
  return `${call.function_name}#${fnv1a(stableStringify(call.arguments ?? {}))}`;
}

/** FNV-1a, 32-bit. Not cryptographic — this is an equality key, not a secret. */
function fnv1a(input: string): string {
  let hash = 0x811c9dc5;
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193) >>> 0;
  }
  return hash.toString(16).padStart(8, "0");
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
  /** Credential-shaped strings already replaced. Safe to render. */
  readonly args: Readonly<Record<string, unknown>>;
  /** The observation keyed to this call, when the agent reported one. */
  readonly result: string | null;
  readonly failed: boolean;
  readonly signature: string;
  /** 1 on first occurrence, 2 on the first repeat, and so on. */
  readonly occurrence: number;
  /** Something credential-shaped was redacted out of this call. */
  readonly redacted: boolean;
}

/** Deep-redact every string in a tool call's arguments. */
function redactValue(value: unknown): unknown {
  return redactArtifact(value);
}

function redactionChanged(raw: unknown, safe: unknown): boolean {
  if (raw === null || safe === null || typeof raw !== "object" || typeof safe !== "object") {
    return !Object.is(raw, safe);
  }
  if (Array.isArray(raw) || Array.isArray(safe)) {
    if (!Array.isArray(raw) || !Array.isArray(safe) || raw.length !== safe.length) return true;
    return raw.some((item, index) => redactionChanged(item, safe[index]));
  }
  const rawEntries = Object.entries(raw as Record<string, unknown>);
  const safeEntries = Object.entries(safe as Record<string, unknown>);
  if (rawEntries.length !== safeEntries.length) return true;
  return rawEntries.some(
    ([key, value], index) =>
      safeEntries[index]?.[0] !== key || redactionChanged(value, safeEntries[index]?.[1]),
  );
}

export interface DerivedStep {
  readonly stepId: number;
  readonly source: AtifSource;
  readonly timestamp: string | null;
  readonly message: string;
  /** The model's thinking on this step, masked; empty when it recorded none. */
  readonly reasoning: string;
  readonly modelName: string | null;
  readonly trajectoryName?: string | null;
  readonly toolCalls: readonly DerivedToolCall[];
  /** Observations that named no call — free-text or unkeyed results. */
  readonly looseResults: readonly string[];
  /** ms since the run's first timestamped step. `null` when untimed. */
  readonly elapsedMs: number | null;
  /** ms this step occupied, i.e. until the next one. `null` for the last. */
  readonly durationMs: number | null;
  /**
   * ms of silence *before* this step. `null` for the first, or when untimed.
   *
   * Separate from `durationMs` because `isStall` is a statement about this
   * gap and nothing else. Labelling a stall with `durationMs` reports the
   * pause that came *after* the step — a step preceded by 90s and followed by
   * 1s reads "stalled 1s", and a stall on the final step reads as no stall at
   * all, while the strip and the header still count it.
   */
  readonly gapBeforeMs: number | null;
  readonly promptTokens: number | null;
  readonly completionTokens: number | null;
  readonly cachedTokens: number | null;
  readonly costUsd: number | null;
  /** Running cost through this step. `null` when the agent omits per-step cost. */
  readonly cumulativeCostUsd: number | null;
  /** Any tool result on this step matched `FAILURE_MARKERS`. */
  readonly hasFailure: boolean;
  /** Something credential-shaped was redacted out of this step. */
  readonly redacted: boolean;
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
  readonly retainedMetrics?: RetainedMetrics | null;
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
  const timedStarts = times.filter((time): time is number => time !== null);
  const firstTime = timedStarts.length ? timedStarts.reduce((earliest, time) => Math.min(earliest, time)) : null;
  const lastTime = timedStarts.length ? timedStarts.reduce((latest, time) => Math.max(latest, time)) : null;

  // Gaps between consecutive *timed* steps, used only to size the threshold.
  const gaps: number[] = [];
  for (let i = 1; i < times.length; i += 1) {
    const previous = times[i - 1];
    const current = times[i];
    if (raw[i - 1]?.extra?.trajectory_name === raw[i]?.extra?.trajectory_name && previous !== null && current !== null) gaps.push(current - previous);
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
    const byCall = new Map<string, AtifObservationResult>();
    const loose: AtifObservationResult[] = [];
    for (const result of results) {
      // Review #4501 (same-id calls): readers look results up by call id, so calls sharing an
      // id are all flagged or all carry the same text; a flag never sits beside a recorded result.
      if (result.extra?.[MISSING_RESULT_KEY] === true) continue;
      if (result.source_call_id) byCall.set(result.source_call_id, result);
      else loose.push(result);
    }

    /**
     * One call, one unkeyed result, nothing else: attribute it.
     *
     * Some agents report an observation with no `source_call_id` — and every
     * observation recovered from an unrecognised shape is unkeyed by
     * construction. Left alone, the call renders "no result recorded"
     * directly above the result it produced, which reads as a missing
     * observation rather than an unlabelled one. The 1:1 case is the only one
     * where the pairing is unambiguous, so it is the only one inferred; two
     * calls and one loose result stays loose rather than being guessed at.
     */
    const calls = step.tool_calls ?? [];
    if (calls.length === 1 && loose.length === 1 && byCall.size === 0) {
      byCall.set(calls[0].tool_call_id, loose[0]);
      loose.length = 0;
    }

    const toolCalls: DerivedToolCall[] = (step.tool_calls ?? []).map((call) => {
      // Signature is computed from the RAW arguments, before redaction: two
      // calls differing only in a redacted token are genuinely different
      // calls, and collapsing them would invent a loop that never happened.
      const signature = callSignature(call);
      const occurrence = (seen.get(signature) ?? 0) + 1;
      seen.set(signature, occurrence);

      const rawArgs = call.arguments ?? {};
      const rawResult = byCall.get(call.tool_call_id) ?? null;
      const args = redactValue(rawArgs) as Readonly<Record<string, unknown>>;
      const result = rawResult === null ? null : redactSecrets(rawResult.content);
      // Failure reads the reader's error flag or the redacted text markers.
      const failed =
        rawResult !== null &&
        result !== null &&
        (rawResult.extra?.[RESULT_ERROR_KEY] === true || isFailureContent(result));

      const stat = toolStats.get(call.function_name) ?? { calls: 0, failures: 0 };
      stat.calls += 1;
      if (failed) stat.failures += 1;
      toolStats.set(call.function_name, stat);

      return {
        id: call.tool_call_id,
        name: call.function_name,
        args,
        result,
        failed,
        signature,
        occurrence,
        redacted:
          redactionChanged(rawArgs, args) ||
          (rawResult !== null && result !== rawResult.content),
      };
    });

    const cost = step.metrics?.cost_usd ?? null;
    if (cost !== null) {
      anyStepCost = true;
      running += cost;
    }

    const time = times[index];
    const trajectoryName = step.extra?.trajectory_name;
    const next = raw[index + 1]?.extra?.trajectory_name === trajectoryName ? times[index + 1] ?? null : null;
    const previous = index > 0 && raw[index - 1]?.extra?.trajectory_name === trajectoryName ? times[index - 1] : null;
    const gap = previous !== null && time !== null ? time - previous : null;

    const rawMessage = step.message ?? "";
    const message = redactSecrets(rawMessage);
    // Review note: thinking is masked with the rest of the step, not when its row opens, because the
    // closed step's credential chip needs the comparison and search must read only masked text.
    const rawReasoning = step.reasoning_content ?? "";
    const reasoning = redactSecrets(rawReasoning);
    // Review #4544 (shown invalid): `loose` holds only results with no `source_call_id`,
    // and every writer of `tool_result_is_error` sets one (claude_code_projection.py,
    // pi_session.py, antigravity_session.py, grok_session.py, Harbor's claude_code.py).
    const looseResults = loose.map((item) => redactSecrets(item.content));

    return {
      stepId: step.step_id,
      source: step.source,
      timestamp: step.timestamp ?? null,
      message,
      reasoning,
      modelName: step.model_name ?? null,
      trajectoryName: typeof step.extra?.trajectory_name === "string" ? step.extra.trajectory_name : null,
      toolCalls,
      // Do not pass `redactSecrets` directly: Array.map's index would become
      // its optional exact-secret collection.
      looseResults,
      elapsedMs: time !== null && firstTime !== null ? time - firstTime : null,
      durationMs: time !== null && next !== null ? next - time : null,
      gapBeforeMs: gap,
      promptTokens: step.metrics?.prompt_tokens ?? null,
      completionTokens: step.metrics?.completion_tokens ?? null,
      cachedTokens: step.metrics?.cached_tokens ?? null,
      costUsd: cost,
      cumulativeCostUsd: anyStepCost ? running : null,
      hasFailure: toolCalls.some((c) => c.failed),
      redacted:
        message !== rawMessage ||
        reasoning !== rawReasoning ||
        toolCalls.some((c) => c.redacted) ||
        looseResults.some((item, itemIndex) => item !== loose[itemIndex].content),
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

  const lastTimestamp = [...raw].reverse().find((s) => s.timestamp)?.timestamp ?? null;
  const metrics = trajectory.final_metrics ?? null;
  const retained = retainedMetricsSchema.safeParse(trajectory.extra?._ge_retained_metrics);
  const retainedMetrics = retained.success ? retained.data : null;

  return {
    summary: {
      agent: trajectory.agent?.name ?? "unknown",
      agentVersion: trajectory.agent?.version ?? null,
      model: trajectory.agent?.model_name ?? null,
      schemaVersion: trajectory.schema_version,
      sessionId: trajectory.session_id ?? null,
      stepCount: steps.length,
      toolCallCount: steps.reduce((n, s) => n + s.toolCalls.length, 0),
      wallMs: timedStarts.length > 1 && firstTime !== null && lastTime !== null ? lastTime - firstTime : null,
      startedAt: raw.find((s) => s.timestamp)?.timestamp ?? null,
      finishedAt: lastTimestamp,
      promptTokens: metrics?.total_prompt_tokens ?? null,
      completionTokens: metrics?.total_completion_tokens ?? null,
      cachedTokens: metrics?.total_cached_tokens ?? null,
      // Prefer the agent's own total; fall back to the per-step sum so a
      // still-running trial shows a meter instead of a dash.
      retainedMetrics,
      costUsd: metrics?.total_cost_usd ?? (retainedMetrics ? null : (anyStepCost ? running : null)),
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
  /** Case-insensitive match over the message, thinking, tool names, args, and results. */
  readonly query?: string;
}

/** A step's message, thinking, calls and results, lowercased, for the viewer's search. */
function stepHaystack(step: DerivedStep): string {
  return [
    step.message,
    step.reasoning,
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
  // Live steps arrive in order: a strictly rising run past the last one only appends.
  const last = existing.length > 0 ? existing[existing.length - 1]!.step_id : -Infinity;
  if (incoming.every((step, i) => step.step_id > (i === 0 ? last : incoming[i - 1]!.step_id))) {
    return [...existing, ...incoming];
  }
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

const STEP_THINKING_PATHS: readonly (readonly string[])[] = [
  ["output_tokens_details", "thinking_tokens"],
  ["completion_tokens_details", "reasoning_tokens"],
  ["reasoning_output_tokens"],
  ["reasoning_tokens"],
  ["thoughts_tokens"],
];

const FINAL_THINKING_KEYS: readonly string[] = [
  "total_reasoning_tokens",
  "reasoning_output_tokens",
];

/** Mirror the server's `metric_number(count=True)`: a whole, non-negative count no larger than `Number.MAX_SAFE_INTEGER`, else null.
 * A review asked to delete this as redundant; it stays because Code rule 2 requires a
 * docstring on every function, and it names the server rule the check copies. */
export function tokenCount(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) return null;
  return value;
}

/** Extract one step's thinking tokens from harness-specific `metrics.extra` paths. */
export function extractStepThinkingTokens(
  metrics: AtifStepMetrics | null | undefined,
): number | null {
  const extra = metrics?.extra;
  if (!extra || typeof extra !== "object") return null;
  for (const path of STEP_THINKING_PATHS) {
    let current: unknown = extra;
    for (const key of path) {
      if (!current || typeof current !== "object") {
        current = undefined;
        break;
      }
      current = (current as Record<string, unknown>)[key];
    }
    const count = tokenCount(current);
    if (count !== null) return count;
  }
  return null;
}

/** Extract trajectory-level thinking tokens: a sealed final total wins, else the turns'
 * sum when every agent turn reports one, matching the server's `covered == eligible` rule. */
export function extractFinalThinkingTokens(
  trajectory: AtifTrajectory,
  ordered: readonly AtifStep[],
): { readonly total: number | null; readonly sealed: boolean } {
  const extra = trajectory.final_metrics?.extra;
  if (extra && typeof extra === "object") {
    for (const key of FINAL_THINKING_KEYS) {
      const count = tokenCount((extra as Record<string, unknown>)[key]);
      if (count !== null) return { total: count, sealed: true };
    }
  }
  let sum = 0;
  let seen = false;
  for (const step of ordered) {
    if (step.source !== "agent" || step.is_copied_context) continue;
    const count = extractStepThinkingTokens(step.metrics);
    if (count === null) return { total: null, sealed: false };
    sum += count;
    seen = true;
  }
  return { total: seen ? tokenCount(sum) : null, sealed: false };
}

/* ─────────────────────────────────────────────────────────────────────────
   ATIF v1 and v2 documents, told apart
   ───────────────────────────────────────────────────────────────────────── */

/** `trajectory.json`, `.atif.jsonl` and `.atif-e.jsonl`, known by content and never by name. */
export type AtifFormat = "v1" | "v2-trajectories" | "v2-events";
export type AtifDetection =
  | { readonly format: AtifFormat; readonly schemaVersion: string | null }
  | { readonly format: null; readonly reason: string };

const V2_VERSION = /^ATIF-v2\.(0|[1-9][0-9]*)$/;

/** *value* when it is a JSON object, else null. */
function asObject(value: unknown): Readonly<Record<string, unknown>> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? (value as Readonly<Record<string, unknown>>) : null;
}

/** *text* parsed, or undefined when it is not JSON. */
function parseJson(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

/** Which ATIF format *text* is, by the SDK's rule: from line 1, or from the whole text for an indented v1 file. */
export function detectAtifFormat(text: string): AtifDetection {
  /** The answer for a text in no known format. */
  const refuse = (reason: string) => ({ format: null, reason });
  const body = text.replace(/^\uFEFF/, "");
  if (!body.trim()) return refuse("The file is empty.");
  const end = body.indexOf("\n");
  const line = parseJson(end < 0 ? body : body.slice(0, end));
  const first = asObject(line);
  if (first?.type === "meta") {
    const { schema_version: version, document_type: kind } = asObject(first.meta) ?? {};
    if (typeof version !== "string" || !V2_VERSION.test(version)) return refuse(`Unsupported ATIF version: ${String(version)}.`);
    if (kind === "events" || kind === "trajectories") return { format: `v2-${kind}`, schemaVersion: version };
    return refuse(`Unsupported ATIF v2 document type: ${String(kind)}.`);
  }
  // Review, shown invalid: "ATIF-v10.0" counts as v1 because the SDK's detect_format takes any "ATIF-v1" prefix.
  const stated = first?.schema_version;
  if (typeof stated === "string" && stated.startsWith("ATIF-v1")) return { format: "v1", schemaVersion: stated };
  if (first?.type === "event") return { format: "v2-events", schemaVersion: null };
  const parsed = line !== undefined && (end < 0 || !body.slice(end).trim()) ? line : parseJson(body);
  if (parsed === undefined) return refuse("The file is not JSON.");
  const whole = asObject(parsed);
  const version = typeof whole?.schema_version === "string" ? whole.schema_version : null;
  if (whole?.type === "meta" || (version && V2_VERSION.test(version))) return refuse("An ATIF v2 file holds one record on each line.");
  if (version?.startsWith("ATIF-v1")) return { format: "v1", schemaVersion: version };
  if (version?.startsWith("ATIF-v")) return refuse(`Unsupported ATIF version: ${version}.`);
  if (!whole || !("steps" in whole || "agent" in whole)) return refuse("The file is not an ATIF document.");
  return { format: "v1", schemaVersion: null };
}

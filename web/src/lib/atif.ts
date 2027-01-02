import { z } from "zod";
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
  AtifV2Action,
  AtifV2CanonicalAction,
  AtifV2Compaction,
  AtifV2ContentPart,
  AtifV2Event,
  AtifV2Extension,
  AtifV2FinalMetrics,
  AtifV2Session,
  AtifV2Step,
  AtifV2StepMetrics,
  AtifV2Trajectory,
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
   ATIF v1 and v2 documents, read into one shape
   ───────────────────────────────────────────────────────────────────────── */

/** `trajectory.json`, `.atif.jsonl` and `.atif-e.jsonl`, told apart by content and never by name. */
export type AtifFormat = "v1" | "v2-trajectories" | "v2-events";
export type AtifDetection =
  | { readonly format: AtifFormat; readonly schemaVersion: string | null }
  | { readonly format: null; readonly reason: string };

export type NormalizedMetrics = NonNullable<ReturnType<typeof readMetrics>>;
export type NormalizedAction = ReturnType<typeof readAction>;
export type NormalizedStep = ReturnType<typeof readStep>;
export type NormalizedTrajectory = ReturnType<typeof readTrajectory>;

export interface NormalizedAtif {
  readonly format: AtifFormat;
  readonly schemaVersion: string | null;
  readonly sessions: readonly { readonly id: string; readonly record: AtifV2Session }[];
  readonly trajectories: readonly NormalizedTrajectory[];
  readonly extensions: readonly AtifV2Extension[];
  /** 1-based lines that are not a usable record, such as the torn last line of a live file. */
  readonly unreadLines: readonly number[];
  /** The v1 document itself, which `deriveRun` reads; null for v2. */
  readonly v1: AtifTrajectory | null;
}

type Json = Record<string, unknown>;

/** *value* when it is a JSON object, else null. */
function asObject(value: unknown): Json | null {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? (value as Json) : null;
}

/** *value* when it is a list, else an empty one. */
function asList<Item>(value: readonly Item[] | null | undefined): readonly Item[] {
  return Array.isArray(value) ? (value as readonly Item[]) : [];
}

/** *value* when it is text, else null. */
function asText(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

/** A recorded number, or the decimal text protojson writes for an int64; else null. */
function measured(value: unknown): number | null {
  const read = typeof value === "string" && /^-?\d+$/.test(value) ? Number(value) : value;
  return typeof read === "number" && Number.isFinite(read) ? read : null;
}

/** *text* parsed, or undefined when it is not JSON. */
function parseJson(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

/** The SDK's detection rule, with the v1 document it had to parse on the way. */
function readHead(body: string): { readonly found: AtifDetection; readonly v1?: Json } {
  /** The answer for a text in no known format. */
  const refuse = (reason: string) => ({ found: { format: null, reason } as const });
  if (!body.trim()) return refuse("The file is empty.");
  const end = body.indexOf("\n");
  const line = parseJson(end < 0 ? body : body.slice(0, end));
  const first = asObject(line);
  if (first?.type === "meta") {
    const { schema_version: version, document_type: kind } = asObject(first.meta) ?? {};
    if (typeof version !== "string" || !V2_VERSION.test(version)) return refuse(`Unsupported ATIF version: ${String(version)}.`);
    if (kind === "events" || kind === "trajectories") return { found: { format: `v2-${kind}`, schemaVersion: version } };
    return refuse(`Unsupported ATIF v2 document type: ${String(kind)}.`);
  }
  // Review, shown invalid: "ATIF-v10.0" counts as v1 because the SDK's detect_format takes any "ATIF-v1" prefix.
  if (first && typeof first.schema_version === "string" && first.schema_version.startsWith("ATIF-v1")) {
    return { found: { format: "v1", schemaVersion: first.schema_version }, ...(end < 0 || !body.slice(end).trim() ? { v1: first } : {}) };
  }
  if (first?.type === "event") return { found: { format: "v2-events", schemaVersion: null } };
  const parsed = line !== undefined && (end < 0 || !body.slice(end).trim()) ? line : parseJson(body);
  if (parsed === undefined) return refuse("The file is not JSON.");
  const whole = asObject(parsed);
  const version = asText(whole?.schema_version);
  if (whole?.type === "meta" || (version && V2_VERSION.test(version))) return refuse("An ATIF v2 file holds one record on each line.");
  const v1 = version?.startsWith("ATIF-v1") ?? false;
  if (version?.startsWith("ATIF-v") && !v1) return refuse(`Unsupported ATIF version: ${version}.`);
  if (!whole || !(v1 || "steps" in whole || "agent" in whole)) return refuse("The file is not an ATIF document.");
  return { found: { format: "v1", schemaVersion: v1 ? version : null }, v1: whole };
}

const V2_VERSION = /^ATIF-v2\.(0|[1-9][0-9]*)$/;
/** *text* without a leading UTF-8 byte order mark. */
const withoutMark = (text: string) => text.replace(/^\uFEFF/, "");

/** Which ATIF format *text* is, from line 1, or from the whole text for an indented v1 file. */
export function detectAtifFormat(text: string): AtifDetection {
  return readHead(withoutMark(text)).found;
}

/** Lists the SDK updates by each entry's name; any other list is replaced whole. */
const NAMED_LISTS = new Set(["skills", "mcp_servers", "subagents", "tools", "environments"]);
/** A producer's own JSON, replaced whole because its keys are not ATIF's to merge. */
const OPAQUE = new Set(["arguments", "data", "parameters", "input_schema", "output_schema", "annotations", "headers", "requested_schema", "blob", "source", "diff"]);
const KEYED_MAPS = new Set(["extensions", "modified_fields"]);

/** The variants set on a canonical action, such as `shell_command`. */
function variantsOf(canonical: Json): string[] {
  return Object.keys(canonical).filter((key) => key !== "mcp" && key !== "extensions" && asObject(canonical[key]));
}

/** Apply a v2 patch to *target* as the SDK's typed merges do: absent and null fields change nothing, nor do *apart*. */
function mergePatch(target: Json, patch: Json, apart: readonly string[] = []): void {
  for (const [key, value] of Object.entries(patch)) {
    // A `__proto__` key would reach the prototype every object shares.
    if (value == null || key === "__proto__" || apart.includes(key)) continue;
    const held = Object.hasOwn(target, key) ? asObject(target[key]) : null;
    const next = asObject(value);
    if (next && held && KEYED_MAPS.has(key)) target[key] = { ...held, ...next };
    else if (next && held && !OPAQUE.has(key)) {
      if (key === "canonical") dropOtherVariants(held, next);
      mergePatch(held, next);
    } else if (NAMED_LISTS.has(key) && Array.isArray(value) && value.length > 0 && value.every((item) => asText(asObject(item)?.name) !== null)) {
      const list = Array.isArray(target[key]) ? [...(target[key] as unknown[])] : [];
      for (const item of value as Json[]) {
        const same = list.map(asObject).find((entry) => entry?.name === item.name);
        if (same) mergePatch(same, item);
        else list.push(item);
      }
      target[key] = list;
    } else target[key] = value;
  }
}

/** Clear the variant a patch replaces; a patch that names only a type keeps the variant there is. */
function dropOtherVariants(held: Json, patch: Json): void {
  const before = variantsOf(held);
  const after = variantsOf(patch);
  if (after.length === 0 && before.length > 0) delete patch.type;
  if (after.length === 0 || (after.length === 1 && before.length === 1 && after[0] === before[0])) return;
  for (const key of [...before, "type"]) delete held[key];
}

/** *part* with the type its one payload implies, when it names none. */
function typedPart(part: AtifV2ContentPart): AtifV2ContentPart {
  if (part.type) return part;
  const media = part.source?.media_type?.split("/")[0] ?? "";
  const implied = part.action_id != null ? "action" : part.text != null ? "text" : part.reasoning ? "reasoning"
    : part.data ? "data" : part.source ? (["image", "audio", "video"].includes(media) ? media : "document") : null;
  return implied ? { ...part, type: implied } : part;
}

/** Whether *part* carries *key* and nothing else that joining would lose. */
function holdsOnly(part: object, key: string): boolean {
  return Object.entries(part).every(([name, value]) => value == null || name === "type" || name === key);
}

/** Whether *reasoning* carries only `text` and `summarized` and nothing else that joining would lose. */
function isPlainReasoning(reasoning: NonNullable<AtifV2ContentPart["reasoning"]>): boolean {
  return Object.entries(reasoning).every(([name, value]) => value == null || name === "text" || name === "summarized");
}

/** Add a streamed part to *parts*, joining plain text or thinking to the same kind just before it. */
function appendPart(parts: AtifV2ContentPart[], incoming: AtifV2ContentPart): void {
  const part = typedPart(incoming);
  const last = parts.at(-1);
  const [a, b] = [last?.reasoning, part.reasoning];
  if (last?.text != null && part.text != null && last.type === part.type && holdsOnly(last, "text") && holdsOnly(part, "text")) {
    parts[parts.length - 1] = { ...last, text: last.text + part.text };
  } else if (a?.text != null && b?.text != null && holdsOnly(last!, "reasoning") && holdsOnly(part, "reasoning")
    && isPlainReasoning(a) && isPlainReasoning(b) && Boolean(a.summarized) === Boolean(b.summarized)) {
    parts[parts.length - 1] = { ...last, reasoning: { ...a, text: a.text + b.text } };
  } else parts.push(part);
}

/** The later of two timestamps, keeping *held* on a tie. */
function later(held: unknown, next: string): string {
  return typeof held === "string" && !(Date.parse(next) > Date.parse(held)) ? held : next;
}

/** One trajectory's events as the tree its rewinds make, with the path now in force. */
interface EventTree {
  readonly nodes: Map<string, { readonly before: string | null; readonly event: AtifV2Event }>;
  /** Where a rewind or trajectory patch that carried no step of its own points. */
  readonly aliases: Map<string, string | null>;
  /** Trajectory patch events that arrived before any step or action node. */
  readonly headerEventIds: Set<string>;
  /** The event that first declared each action on its branch. */
  readonly declared: Map<string, string>;
  readonly displacedTips: string[];
  active: Set<string>;
  head: string | null;
}

/** The ids from *leaf* back to the first event. */
function pathTo(tree: EventTree, leaf: string | null): string[] {
  const path: string[] = [];
  for (let id = leaf; id !== null; id = tree.nodes.get(id)?.before ?? null) path.push(id);
  return path;
}

/** Hang a trajectory, step, action or rewind event on *tree*, moving the active path when it rewinds. */
function addEvent(tree: EventTree, event: AtifV2Event): void {
  if (event.branch && !event.action) {
    const after = event.branch.after_event_id ?? null;
    const target = after === null || tree.nodes.has(after) ? after : tree.aliases.get(after);
    // An event id nobody sent is no place to rewind to, so the event follows on.
    if (target !== undefined && target !== tree.head) {
      if (tree.head !== null) tree.displacedTips.push(tree.head);
      tree.head = target;
      tree.active = new Set(pathTo(tree, target));
    }
  }
  if (!event.step && !event.action) {
    tree.aliases.set(event.event_id, tree.head);
    if (event.trajectory && tree.nodes.size === 0) tree.headerEventIds.add(event.event_id);
    return;
  }
  const owner = event.action ? tree.declared.get(event.action.action_id) : undefined;
  if (owner !== undefined && !tree.active.has(owner)) {
    // A late result belongs to the branch that made the call, not to the one that replaced it.
    const tip = tree.displacedTips.findIndex((leaf) => pathTo(tree, leaf).includes(owner));
    if (tip >= 0) {
      tree.nodes.set(event.event_id, { before: tree.displacedTips[tip], event });
      tree.displacedTips[tip] = event.event_id;
      return;
    }
  }
  tree.nodes.set(event.event_id, { before: tree.head, event });
  tree.head = event.event_id;
  tree.active.add(event.event_id);
  for (const { action_id: id } of event.action ? [event.action] : asList(event.step?.actions)) {
    if (!tree.active.has(tree.declared.get(id) ?? "")) tree.declared.set(id, event.event_id);
  }
}

/** A step being folded; its lists are its own to grow. */
interface StepDraft {
  readonly fields: Json;
  readonly eventIds: string[];
  readonly content: AtifV2ContentPart[];
  readonly actions: Map<string, { readonly fields: Json; readonly eventIds: string[]; readonly output: AtifV2ContentPart[] }>;
  readonly citations: unknown[];
  responseId: string | null;
}

/** Fold an action's slice into *draft*; output with no end time of its own ends a lone action event. */
function foldAction(draft: StepDraft, action: AtifV2Action, event: AtifV2Event, lone: boolean): void {
  const { action_id: id, output, errored, end_time: ended } = action;
  const held = draft.actions.get(id) ?? { fields: { action_id: id }, eventIds: [], output: [] };
  draft.actions.set(id, held);
  if (held.eventIds.at(-1) !== event.event_id) held.eventIds.push(event.event_id);
  mergePatch(held.fields, action, ["event_ids", "output", "errored", "end_time"]);
  if (errored === true || action.error != null) held.fields.errored = true;
  else if (errored === false) held.fields.errored ??= false;
  for (const part of asList(output)) appendPart(held.output, part);
  const end = ended ?? (lone && asList(output).length > 0 ? event.timestamp : null);
  if (end !== null) held.fields.end_time = later(held.fields.end_time, end);
  const actionEnd = asText(held.fields.end_time);
  if (actionEnd !== null) draft.fields.end_time = later(draft.fields.end_time, actionEnd);
}

/** Fold one event's step slice or lone action into *draft*. */
function foldInto(draft: StepDraft, event: AtifV2Event): void {
  const step: Partial<AtifV2Step> = event.step ?? {};
  const { start_time: start, end_time: end } = step;
  const opening = draft.eventIds.length === 0;
  draft.eventIds.push(event.event_id);
  draft.responseId ??= event.response_id ?? null;
  if (opening) draft.fields.start_time = start ?? event.timestamp;
  else if (start && later(start, String(draft.fields.start_time)) !== start) draft.fields.start_time = start;
  draft.fields.end_time = later(draft.fields.end_time, end ?? event.timestamp);
  mergePatch(draft.fields, step, ["source", "step_id", "event_ids", "start_time", "end_time", "content", "actions", "citations"]);
  for (const part of asList(step.content)) appendPart(draft.content, part);
  for (const action of asList(step.actions)) foldAction(draft, action, event, false);
  draft.citations.push(...asList(step.citations));
  if (event.action) {
    const id = event.action.action_id;
    if (!draft.content.some((part) => part.action_id === id)) draft.content.push({ type: "action", action_id: id });
    foldAction(draft, event.action, event, true);
  }
}

/** Fold a path of events into steps by the SDK's turn rules (R2 to R10 in its `consolidation.py`). */
function foldEvents(events: readonly AtifV2Event[]): AtifV2Step[] {
  const drafts: StepDraft[] = [];
  const byResponse = new Map<string, StepDraft>();
  const byAction = new Map<string, StepDraft>();
  let current = null as StepDraft | null;
  let observed = false;
  /** Open a new draft step for *source* and append it to *drafts*. */
  const open = (source: string) => {
    const draft: StepDraft = { fields: { source }, eventIds: [], content: [], actions: new Map(), citations: [], responseId: null };
    drafts.push(draft);
    return draft;
  };
  for (const event of events) {
    const { step, action, response_id: response } = event;
    const owner = action ? byAction.get(action.action_id) : undefined;
    if (action && owner) {
      // Review, shown invalid: R2 appends event ids to the action, not the step (SDK consolidation.py:945,1249-1271).
      foldAction(owner, action, event, true);
      if (owner === current) observed = true;
      continue;
    }
    let target = response != null && step?.source !== "user" && step?.source !== "system" ? byResponse.get(response) : undefined;
    if (step && (step.source === "user" || step.source === "system")) {
      current = null;
      const last = drafts.at(-1);
      target = last && summarizesCompaction(last, step) ? last : open(step.source);
    } else if (!target && step?.source === "agent") {
      const said = Object.entries(step).filter(([key, value]) =>
        !["source", "step_id", "event_ids"].includes(key) && value != null && !(Array.isArray(value) && value.length === 0));
      if (said.every(([key]) => key === "metrics" || key === "stop_reason")) {
        // Usage that arrives late belongs to the last agent turn, and opens none of its own.
        // Review, shown invalid: dropping orphan usage matches SDK R9 (consolidation.py:1350-1375).
        target = current?.fields.source === "agent" ? current : [...drafts].reverse().find((draft) => draft.fields.source === "agent");
        if (said.length === 0 || !target) continue;
      }
    }
    if (!target) {
      const joins: boolean = !observed && response == null && current?.fields.stop_reason == null;
      target = current && joins ? current : open(step?.source ?? "agent");
      current = target;
      observed = false;
    }
    foldInto(target, event);
    if (response != null && !byResponse.has(response)) byResponse.set(response, target);
    for (const id of target.actions.keys()) byAction.set(id, target);
  }
  return drafts.map((draft, index) => {
    const metrics = asObject(draft.fields.metrics);
    if (metrics && draft.responseId !== null) metrics.response_id ??= draft.responseId;
    return {
      ...draft.fields,
      step_id: index + 1,
      event_ids: draft.eventIds,
      content: draft.content,
      actions: [...draft.actions.values()].map((held) => ({ ...held.fields, event_ids: held.eventIds, output: held.output })),
      citations: draft.citations,
    } as unknown as AtifV2Step;
  });
}

/** A compaction record with its int64 fields read as numbers, keeping absent fields absent. */
function readCompaction(comp: AtifV2Compaction): AtifV2Compaction {
  return {
    ...comp,
    ...(comp.step_id_start !== undefined ? { step_id_start: measured(comp.step_id_start) } : {}),
    ...(comp.step_id_end !== undefined ? { step_id_end: measured(comp.step_id_end) } : {}),
    ...(comp.tokens_before !== undefined ? { tokens_before: measured(comp.tokens_before) } : {}),
    ...(comp.tokens_after !== undefined ? { tokens_after: measured(comp.tokens_after) } : {}),
  };
}

/** Resolve compaction `step_id_start` and `step_id_end` from `event_id_*`, mapping pre-step headers to step 1. */
function resolveCompactionRanges(steps: readonly AtifV2Step[], headers: ReadonlySet<string>, aliases: ReadonlyMap<string, string | null>): AtifV2Step[] {
  const byEvent = new Map<string, number>();
  for (const step of steps) {
    const stepId = measured(step.step_id) ?? 0;
    for (const id of asList(step.event_ids)) byEvent.set(id, stepId);
    for (const action of asList(step.actions)) {
      for (const id of asList(action.event_ids)) byEvent.set(id, stepId);
    }
  }
  /** Step id for compaction reference *id*, or null when neither a step nor a pre-step header matches. */
  const stepOf = (id: string | null | undefined): number | null => {
    if (id == null) return null;
    const direct = byEvent.get(id);
    if (direct != null) return direct;
    if (headers.has(id)) return 1;
    const resolved = aliases.get(id);
    if (resolved == null) return null;
    return byEvent.get(resolved) ?? (headers.has(resolved) ? 1 : null);
  };
  return steps.map((step) => {
    const comp = step.compaction;
    if (!comp) return step;
    const start = measured(comp.step_id_start) ?? stepOf(comp.event_id_start);
    const end = measured(comp.step_id_end) ?? stepOf(comp.event_id_end);
    return {
      ...step,
      compaction: readCompaction({
        ...comp,
        ...(start != null ? { step_id_start: start } : {}),
        ...(end != null ? { step_id_end: end } : {}),
      }),
    };
  });
}

/** Whether *step* only adds the summary to the compaction *last* marked. */
function summarizesCompaction(last: StepDraft, step: AtifV2Step): boolean {
  const before = last.fields.source === "system" ? (asObject(last.fields.compaction) as AtifV2Compaction | null) : null;
  const next = step.source === "system" ? step.compaction : null;
  if (!before || !next || before.summary != null || next.summary == null) return false;
  if ([next.event_id_start, next.event_id_end, next.step_id_start, next.step_id_end].some((bound) => bound != null)) return false;
  return next.boundary == null || before.boundary == null || next.boundary === before.boundary;
}

/** Usage and timing as recorded: null is "not recorded", and a recorded 0 stays 0. *prefix* reads a run's totals. */
function readMetrics(metrics: AtifV2StepMetrics | AtifV2FinalMetrics | null | undefined, prefix: "" | "total_" = "") {
  const fields = asObject(metrics);
  if (!fields) return null;
  /** Read token count *name* with *prefix*, or null when absent. */
  const count = (name: string) => tokenCount(measured(fields[`${prefix}${name}_tokens`]));
  return {
    inputTokens: count("input"),
    outputTokens: count("output"),
    cacheReadTokens: count("cache_read"),
    cacheWriteTokens: count("cache_write"),
    reasoningTokens: count("reasoning"),
    costUsd: measured(fields[`${prefix}cost_usd`]),
    costSource: asText(fields.cost_source),
    timeToFirstTokenMs: measured(fields.time_to_first_token_ms),
    durationMs: measured(fields[`${prefix}duration_ms`]),
  };
}

/** The text of *parts*, in order; null when there is none. */
function textOf(parts: readonly AtifV2ContentPart[]): string | null {
  const texts = parts.flatMap((part) => (part.type === "text" && part.text != null ? [part.text] : []));
  return texts.length > 0 ? texts.join("") : null;
}

/** *canonical* and any actions inside it, each with the type its one variant implies. */
function typedCanonical(canonical: AtifV2CanonicalAction): AtifV2CanonicalAction {
  const [variant, ...others] = variantsOf(canonical);
  const nested = canonical.multi?.actions as readonly AtifV2CanonicalAction[] | undefined;
  return {
    ...canonical,
    type: canonical.type ?? (others.length === 0 ? variant : null),
    ...(nested ? { multi: { ...canonical.multi, actions: asList(nested).map(typedCanonical) } } : {}),
  };
}

/** An action read for display; `record` is the whole v2 action, for what is not lifted out here. */
function readAction(action: AtifV2Action) {
  const canonical = action.canonical ? typedCanonical(action.canonical) : null;
  const [start, end] = [ms(action.start_time), ms(action.end_time)];
  const metrics = readMetrics(action.metrics);
  const output = asList(action.output).map(typedPart);
  return {
    id: action.action_id,
    name: action.name ?? null,
    /** `shell_command`, `file_write`, `web_fetch` and so on; null when the harness mapped none. */
    canonicalType: canonical?.type ?? null,
    outputText: textOf(output),
    exitCode: measured(canonical?.shell_command?.exit_code ?? canonical?.script_exec?.exit_code),
    /** What the harness recorded, never guessed from the output's text. */
    errored: action.errored ?? (action.error ? true : null),
    approval: action.approval ?? null,
    startTime: action.start_time ?? null,
    endTime: action.end_time ?? null,
    durationMs: metrics?.durationMs ?? (start !== null && end !== null && end >= start ? end - start : null),
    parentActionId: action.parent_action_id ?? null,
    metrics,
    record: { ...action, canonical, output },
  };
}

/** A v2 step read for display; `record.content` keeps the order its text, thinking and actions came in. */
function readStep(step: AtifV2Step, looseResults: readonly string[] = []) {
  const content = asList(step.content).map(typedPart);
  const actions = asList(step.actions).map(readAction);
  return {
    stepId: measured(step.step_id) ?? 0,
    source: step.source,
    message: textOf(content) ?? "",
    reasoning: content.flatMap((part) => (part.reasoning?.text ? [part.reasoning.text] : [])).join("\n\n"),
    startTime: step.start_time ?? null,
    endTime: step.end_time ?? null,
    stopReason: step.stop_reason ?? null,
    compaction: step.compaction ? readCompaction(step.compaction) : null,
    metrics: readMetrics(step.metrics),
    actions,
    /** v1 results that name no call. */
    looseResults,
    record: { ...step, content, actions: actions.map((action) => action.record) },
  };
}

/** A run read for display; `record` keeps its status, lineage and tags. */
function readTrajectory(id: string | null, sessionId: string | null, record: AtifV2Trajectory, steps: readonly NormalizedStep[], displacedEventIds: readonly string[]) {
  return {
    id,
    sessionId,
    agent: record.agent ?? null,
    environments: asList(record.environments),
    /** The recorded totals; null when none were, never a sum of steps. */
    totals: readMetrics(record.final_metrics, "total_"),
    steps: [...steps].sort((a, b) => a.stepId - b.stepId),
    /** Events a rewind or retry took off the path `steps` follows. */
    displacedEventIds,
    record,
  };
}

/** The first of *keys* that *extra* records as a count. */
function aliased(extra: Json | null | undefined, keys: readonly string[]): number | null {
  return keys.map((key) => tokenCount(extra?.[key])).find((count) => count !== null) ?? null;
}

/** A v1 step in v2 terms, and the results that name no call. What v1 does not record stays absent. */
function upgradeStep(step: AtifStep): NormalizedStep {
  const calls = asList(step.tool_calls);
  const results = parseObservation(step.observation).filter((result) => result.extra?.[MISSING_RESULT_KEY] !== true);
  // A lone call owns a lone unkeyed result, as in `deriveRun`.
  const lone = calls.length === 1 && results.length === 1 && !results[0].source_call_id;
  const { metrics, extra } = step;
  return readStep({
    step_id: step.step_id,
    source: step.source,
    start_time: step.timestamp,
    model: step.model_name ? { name: step.model_name } : null,
    stop_reason: asText(extra?.stop_reason),
    content: [
      ...(step.reasoning_content ? [{ reasoning: { text: step.reasoning_content } }] : []),
      ...(step.message ? [{ text: step.message }] : []),
      ...calls.map((call) => ({ action_id: call.tool_call_id })),
    ],
    actions: calls.map((call) => {
      const own = lone ? results : results.filter((result) => result.source_call_id === call.tool_call_id);
      return {
        action_id: call.tool_call_id,
        name: call.function_name,
        arguments: call.arguments,
        output: own.map((result) => ({ text: result.content })),
        errored: own.some((result) => result.extra?.[RESULT_ERROR_KEY] === true) ? true : null,
      };
    }),
    metrics: metrics && {
      input_tokens: metrics.prompt_tokens,
      output_tokens: metrics.completion_tokens,
      cache_read_tokens: metrics.cached_tokens,
      cache_write_tokens: aliased(metrics.extra, ["cache_write_input_tokens", "cache_creation_input_tokens"]),
      reasoning_tokens: extractStepThinkingTokens(metrics),
      cost_usd: metrics.cost_usd,
      cost_source: asText(metrics.extra?.cost_source),
    },
  }, lone ? [] : results.filter((result) => !calls.some((call) => call.tool_call_id === result.source_call_id)).map((result) => result.content));
}

/** A v1 document as the one trajectory it holds. */
function upgradeTrajectory({ agent, final_metrics: final, session_id: sessionId, steps }: AtifTrajectory): NormalizedTrajectory {
  return readTrajectory(null, sessionId ?? null, {
    agent: agent && { name: agent.name, version: agent.version, model: agent.model_name ? { name: agent.model_name } : null },
    final_metrics: final && {
      total_input_tokens: final.total_prompt_tokens,
      total_output_tokens: final.total_completion_tokens,
      total_cache_read_tokens: final.total_cached_tokens,
      total_cache_write_tokens: aliased(final.extra, ["total_cache_write_input_tokens", "total_cache_creation_input_tokens"]),
      total_reasoning_tokens: aliased(final.extra, FINAL_THINKING_KEYS),
      total_cost_usd: final.total_cost_usd,
      cost_source: asText(final.extra?.cost_source),
    },
  }, asList(steps).filter((item): item is AtifStep => asObject(item) !== null).map(upgradeStep), []);
}

/** A v2 trajectory while its lines are read: steps written whole, or events to fold. */
interface TrajectoryDraft {
  sessionId: string | null;
  readonly record: Json;
  readonly steps: AtifV2Step[];
  readonly tree: EventTree;
}

const nonEmptyString = z.string().min(1);
const jsonObject = z.object({}).passthrough();
const canonicalSchema: z.ZodType<AtifV2CanonicalAction> = z.lazy(() =>
  z.object({ multi: z.object({ actions: z.array(canonicalSchema).nullish() }).passthrough().nullish() }).passthrough(),
);
const contentPartSchema = z.object({
  type: z.string().nullish(),
  text: z.string().nullish(),
  action_id: z.string().nullish(),
  reasoning: z.object({ text: z.string().nullish() }).passthrough().nullish(),
  source: z.object({ media_type: z.string().nullish() }).passthrough().nullish(),
  data: jsonObject.nullish(),
}).passthrough();
const actionSchema = z.object({
  action_id: nonEmptyString,
  name: z.string().nullish(),
  parent_action_id: z.string().nullish(),
  errored: z.boolean().nullish(),
  error: jsonObject.nullish(),
  approval: jsonObject.nullish(),
  start_time: z.string().nullish(),
  end_time: z.string().nullish(),
  event_ids: z.array(z.string()).nullish(),
  output: z.array(contentPartSchema).nullish(),
  canonical: canonicalSchema.nullish(),
  metrics: jsonObject.nullish(),
}).passthrough();
const stepSchema = z.object({
  source: z.string(),
  step_id: z.union([z.number(), z.string()]).nullish(),
  event_ids: z.array(z.string()).nullish(),
  start_time: z.string().nullish(),
  end_time: z.string().nullish(),
  stop_reason: z.string().nullish(),
  content: z.array(contentPartSchema).nullish(),
  actions: z.array(actionSchema).nullish(),
  citations: z.array(jsonObject).nullish(),
  compaction: jsonObject.nullish(),
  metrics: jsonObject.nullish(),
}).passthrough();
const eventStepSchema = stepSchema.extend({ source: z.string().nullish() });
const eventSchema = z.object({
  event_id: nonEmptyString,
  timestamp: nonEmptyString,
  response_id: z.string().nullish(),
  branch: jsonObject.nullish(),
  session: jsonObject.nullish(),
  trajectory: jsonObject.nullish(),
  step: eventStepSchema.nullish(),
  action: actionSchema.nullish(),
}).passthrough().refine((event) => {
  const payloads = [event.session, event.trajectory, event.step, event.action].filter((payload) => payload != null).length;
  return payloads === 1 || (payloads === 0 && event.branch != null);
});
const v2PayloadSchemas: Readonly<Record<string, z.ZodType>> = {
  event: eventSchema,
  session: jsonObject,
  trajectory: jsonObject,
  step: stepSchema,
  extension: jsonObject,
};

/** Read a v2 document line by line; a line that is no usable record is listed and the rest still read. */
function readV2(body: string) {
  const sessions = new Map<string, Json>();
  const drafts = new Map<string, TrajectoryDraft>();
  const seen = new Set<string>();
  const extensions: AtifV2Extension[] = [];
  /** Take one record, or say it cannot be used. */
  const take = (line: Json): boolean => {
    const type = String(line.type);
    // `meta` and unknown minor-version record types are skipped rather than marked unread.
    const schema = Object.hasOwn(v2PayloadSchemas, type) ? v2PayloadSchemas[type] : undefined;
    if (!schema) return "type" in line;
    const payload = asObject(line[type]);
    if (!payload || !schema.safeParse(payload).success) return false;
    const event = type === "event" ? (payload as AtifV2Event) : null;
    if (type === "extension") return extensions.push(payload as unknown as AtifV2Extension) > 0;
    const session = type === "session" ? payload : asObject(event?.session);
    const [sessionId, id] = [asText(line.session_id), asText(line.trajectory_id)];
    const scope = session ? sessionId : id;
    if (!scope) return false;
    const key = JSON.stringify([Boolean(session), scope, event?.event_id]);
    if (event && seen.has(key)) return true;
    seen.add(key);
    if (session) {
      if (!sessions.has(scope)) sessions.set(scope, {});
      mergePatch(sessions.get(scope)!, session);
      return true;
    }
    const draft: TrajectoryDraft = drafts.get(scope) ?? { sessionId, record: {}, steps: [],
      tree: { nodes: new Map(), aliases: new Map(), headerEventIds: new Set(), declared: new Map(), displacedTips: [], active: new Set<string>(), head: null } };
    drafts.set(scope, draft);
    draft.sessionId ??= sessionId;
    const patch = type === "trajectory" ? payload : asObject(event?.trajectory);
    if (event) addEvent(draft.tree, event);
    if (patch) mergePatch(draft.record, patch);
    else if (!event) draft.steps.push(payload as unknown as AtifV2Step);
    return true;
  };
  const unreadLines = body.split("\n").flatMap((text, index) => {
    const line = text.trim() ? asObject(parseJson(text)) : null;
    return !text.trim() || (line && take(line)) ? [] : [index + 1];
  });
  return {
    sessions: [...sessions].map(([id, record]) => ({ id, record })),
    trajectories: [...drafts].map(([id, { sessionId, record, steps, tree }]) => {
      const path = pathTo(tree, tree.head).reverse().map((event) => tree.nodes.get(event)!.event);
      const displaced = [...tree.nodes.keys()].filter((event) => !tree.active.has(event));
      const folded = resolveCompactionRanges(foldEvents(path), tree.headerEventIds, tree.aliases);
      return readTrajectory(id, sessionId, record, [...steps, ...folded].map((step) => readStep(step)), displaced);
    }),
    extensions,
    unreadLines,
  };
}

/**
 * Read an ATIF v1 or v2 document into one shape, throwing the detector's reason when it is neither.
 * Text is as recorded, so a viewer masks it with `redactArtifact` as `deriveRun` does.
 */
export function normalizeAtif(text: string): NormalizedAtif {
  const body = withoutMark(text);
  const { found, v1 } = readHead(body);
  if (found.format === null) throw new Error(found.reason);
  const document = v1 as unknown as AtifTrajectory | undefined;
  if (found.format === "v1" && !document) throw new Error("The file is not a single JSON object.");
  return {
    ...found,
    ...(document ? { sessions: [], trajectories: [upgradeTrajectory(document)], extensions: [], unreadLines: [] } : readV2(body)),
    v1: document ?? null,
  };
}

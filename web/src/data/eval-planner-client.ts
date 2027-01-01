import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

import { DatasetRequestError, errorDetail } from "./dataset-client";

// The hosted Eval Planner's records become front-end types here (ADR-0134).
// The proxy returns open records, so keep every key in a response.

/** What is safe in the proxy's address. How long an id may be is the service's rule. */
// `$` without the `m` flag matches only the end of the input, so a trailing
// newline fails here. Checked with node against "plan\n" and "plan\r\n" (2027-01-01).
const PLAN_ID_RE = /^[a-z0-9][a-z0-9_-]*$/;

/**
 * A plan id the proxy will forward.
 * Throws before the request: the proxy answers 404 for anything else.
 */
export function assertEvalPlanId(planId: string): string {
  if (!PLAN_ID_RE.test(planId)) {
    throw new Error(
      `invalid plan id ${JSON.stringify(planId)}; use lowercase letters, digits, '-' or '_'`,
    );
  }
  return planId;
}

/** The address of one plan, rejected before the request when the id is not forwardable. */
function planPath(planId: string, tail = ""): string {
  return `/refinement/eval-planner/plans/${encodeURIComponent(assertEvalPlanId(planId))}${tail}`;
}

/** A stale-version or repeated-form conflict the proxy carried back (ADR-0134). */
export const evalPlannerConflictSchema = z
  .object({
    error: z.string(),
    summary: z.string(),
    version: z.number().int().nonnegative().optional(),
  })
  .passthrough();
export type EvalPlannerConflict = z.infer<typeof evalPlannerConflictSchema>;

/**
 * A 409 whose detail names the conflict.
 * Still a `DatasetRequestError`, so a catch of that class sees it too.
 */
export class EvalPlannerConflictError extends DatasetRequestError {
  /** Keep the conflict beside the status, so a page can reload from it. */
  constructor(readonly conflict: EvalPlannerConflict) {
    super(conflict.summary, 409);
    this.name = "EvalPlannerConflictError";
  }
}

/** A signal for one planner request. */
export interface EvalPlannerOptions {
  signal?: AbortSignal;
}

/**
 * The proxy's answer, with a named 409 conflict kept whole.
 * Every other refusal is the plain `DatasetRequestError`.
 */
async function plannerJson(
  path: string,
  method: "GET" | "POST",
  body?: object,
  signal?: AbortSignal,
): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method,
    signal,
    ...(body ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}),
  });
  const payload: unknown = await response.json().catch(() => null);
  if (response.ok) return payload;
  if (response.status === 409 && payload && typeof payload === "object" && "detail" in payload) {
    const parsed = evalPlannerConflictSchema.safeParse(payload.detail);
    if (parsed.success) throw new EvalPlannerConflictError(parsed.data);
  }
  throw new DatasetRequestError(
    errorDetail(payload, response.status, `Eval Planner request failed with HTTP ${response.status}`),
    response.status,
  );
}

/** The shared catalog. The service returns one object. */
export const evalPlannerCatalogSchema = z
  .object({ format: z.literal(1), catalog: z.object({}).passthrough() })
  .passthrough();
export type EvalPlannerCatalog = z.infer<typeof evalPlannerCatalogSchema>;

/** A catalog search. The service returns the matches under `search`. */
export const evalPlannerSearchSchema = z
  .object({ format: z.literal(1), search: z.object({}).passthrough() })
  .passthrough();
export type EvalPlannerSearch = z.infer<typeof evalPlannerSearchSchema>;

/** Filters for a catalog search. An omitted one takes the proxy's default. */
export const evalPlannerSearchInputSchema = z
  .object({
    q: z.string().optional(),
    tier: z.string().optional(),
    backend: z.string().optional(),
    limit: z.number().int().positive().optional(),
    offset: z.number().int().nonnegative().optional(),
  })
  .strict();
export type EvalPlannerSearchInput = z.infer<typeof evalPlannerSearchInputSchema>;

/** A row of the plan list. The version lives on the detail, so a row has none. */
export const evalPlanSummarySchema = z
  .object({ id: z.string(), name: z.string() })
  .passthrough();
export type EvalPlanSummary = z.infer<typeof evalPlanSummarySchema>;

/** The plan list envelope. */
export const evalPlansResponseSchema = z
  .object({ format: z.literal(1), plans: z.array(evalPlanSummarySchema) })
  .passthrough();
export type EvalPlansResponse = z.infer<typeof evalPlansResponseSchema>;

/** A stored draft. Unnamed keys survive the parse. */
export const evalPlanSchema = z
  .object({ id: z.string(), name: z.string() })
  .passthrough();
export type EvalPlan = z.infer<typeof evalPlanSchema>;

/** A draft and the version an edit must send back. */
export const evalPlanDetailSchema = z
  .object({ format: z.literal(1), plan: evalPlanSchema, version: z.number().int().nonnegative() })
  .passthrough();
export type EvalPlanDetail = z.infer<typeof evalPlanDetailSchema>;

/** A graph edit. The service merges it over the stored graph by identity. */
export const evalPlanGraphSchema = z
  .object({
    nodes: z.array(z.object({}).passthrough()),
    edges: z.array(z.object({}).passthrough()),
  })
  .passthrough();

/**
 * Fields sent over a stored draft.
 * An omitted field keeps its value, because the service dumps with `exclude_unset`.
 */
export const evalPlanUpdateInputSchema = z
  .object({
    request_id: z.string(),
    expected_version: z.number().int().nonnegative(),
    name: z.string().optional(),
    description: z.string().optional(),
    base_gym: z.string().nullable().optional(),
    notes: z.array(z.string()).optional(),
    graph: evalPlanGraphSchema.optional(),
  })
  .strict();
export type EvalPlanUpdateInput = z.infer<typeof evalPlanUpdateInputSchema>;

/** A confirmed deletion of the version the owner read. */
export const deleteEvalPlanInputSchema = z
  .object({
    request_id: z.string(),
    expected_version: z.number().int().nonnegative(),
    confirm: z.literal(true),
  })
  .strict();
export type DeleteEvalPlanInput = z.infer<typeof deleteEvalPlanInputSchema>;

/** A workflow id the proxy accepts. FastAPI parses the same text as a UUID. */
const workflowIdSchema = z.guid();

/** A trace search. `workflow_id` is required; the proxy defaults the rest. */
export const evalPlannerTracesParamsSchema = z
  .object({
    workflow_id: workflowIdSchema,
    lane: z.string().optional(),
    run: z.string().optional(),
    q: z.string().optional(),
    limit: z.number().int().positive().optional(),
  })
  .strict();
export type EvalPlannerTracesParams = z.infer<typeof evalPlannerTracesParamsSchema>;

/** Imported sessions matching a trace search. The service returns `sessions`. */
export const evalPlannerTracesSchema = z
  .object({ format: z.literal(1), sessions: z.array(z.object({}).passthrough()) })
  .passthrough();
export type EvalPlannerTraces = z.infer<typeof evalPlannerTracesSchema>;

/** The scope presets the service accepts. */
const SCOPE_PRESETS = [
  "pr_and_review",
  "rex_delivery",
  "bot_escalation",
  "saas_workflow",
  "smart_default",
  "everything",
] as const;

/** A GitHub connection and an optional branch, folder and role. */
export const evalPlanSourceInputSchema = z.strictObject({
  repo_source_id: z.guid(),
  ref: z.string().nullish(),
  folder: z.string().nullish(),
  role: z.string().nullish(),
});
export type EvalPlanSourceInput = z.infer<typeof evalPlanSourceInputSchema>;

const planScanSchema = z.strictObject({
  request_id: z.guid(),
  sources: z.array(evalPlanSourceInputSchema).min(1),
  auto_convert: z.boolean().optional(),
});

const blankPlanSchema = z.strictObject({
  request_id: z.string(),
  name: z.string(),
  description: z.string().optional(),
  base_gym: z.string().nullish(),
});

/** Only a draft created from repositories can specify initial scope. */
export const createEvalPlanInputSchema = z.union([
  blankPlanSchema,
  blankPlanSchema.extend({
    ...planScanSchema.shape,
    name: z.string().optional(),
    plan_id: z.string().regex(PLAN_ID_RE).nullish(),
    goal: z.string().nullish(),
    preset: z.enum(SCOPE_PRESETS).nullish(),
  }),
]);
export type CreateEvalPlanInput = z.infer<typeof createEvalPlanInputSchema>;

/** The complete set of sources for the selected version. */
export const rescanEvalPlanInputSchema = planScanSchema.extend({
  expected_version: z.number().int().nonnegative(),
});
export type RescanEvalPlanInput = z.infer<typeof rescanEvalPlanInputSchema>;

/** How far a node runs. `in_scope` and `out_of_scope` are scope choices, not fidelity. */
const NODE_OVERRIDES = ["in_scope", "out_of_scope", "off", "simplified", "extended"] as const;

/** A fidelity level the service stores. */
const FIDELITY_LEVELS = ["off", "simplified", "extended"] as const;

/** A scope edit. The catalog names the capabilities, so they stay plain strings. */
export const scopeEvalPlanInputSchema = z
  .object({
    request_id: z.guid(),
    expected_version: z.number().int().nonnegative(),
    workflow_id: workflowIdSchema.nullable().optional(),
    lane: z.string().nullable().optional(),
    run: z.string().nullable().optional(),
    session_id: z.string().nullable().optional(),
    preset: z.enum(SCOPE_PRESETS).nullable().optional(),
    capabilities: z.array(z.string()).nullable().optional(),
    goal_text: z.string().nullable().optional(),
    separate_migration_db: z.boolean().nullable().optional(),
    node_overrides: z.record(z.string(), z.enum(NODE_OVERRIDES)).nullable().optional(),
    fidelity_overrides: z.record(z.string(), z.enum(FIDELITY_LEVELS)).nullable().optional(),
    reset_locks: z.boolean().optional(),
    auto_convert: z.boolean().optional(),
  })
  .strict();
export type ScopeEvalPlanInput = z.infer<typeof scopeEvalPlanInputSchema>;

/** A conversion recompute. The service reads only the request and the version. */
export const convertEvalPlanInputSchema = z
  .object({
    request_id: z.guid(),
    expected_version: z.number().int().nonnegative(),
  })
  .strict();
export type ConvertEvalPlanInput = z.infer<typeof convertEvalPlanInputSchema>;

/** The states a recorded check can take. */
const CHECK_STATUSES = ["pending", "verified", "failed", "skipped"] as const;

/** A recorded check. `stage` defaults to `rehearse` on the service when omitted. */
export const recordEvalPlanCheckInputSchema = z
  .object({
    request_id: z.guid(),
    expected_version: z.number().int().nonnegative(),
    id: z.string(),
    status: z.enum(CHECK_STATUSES).nullable().optional(),
    note: z.string().nullable().optional(),
    title: z.string().nullable().optional(),
    stage: z.string().optional(),
    node_id: z.string().nullable().optional(),
  })
  .strict();
export type RecordEvalPlanCheckInput = z.infer<typeof recordEvalPlanCheckInputSchema>;

/** The handoff stages a brief can render. */
const BRIEF_STAGES = ["deep_scan", "scaffold_gaps", "seed_capture", "rehearse_export"] as const;

/** The stages a brief preview accepts, in the order the selector shows them. */
export const evalPlanBriefStageSchema = z.enum(BRIEF_STAGES);

/** A brief preview. The service renders `scaffold_gaps` when `stage` is omitted. */
export const previewEvalPlanBriefInputSchema = z
  .object({ stage: z.enum(BRIEF_STAGES).optional() })
  .strict();
export type PreviewEvalPlanBriefInput = z.infer<typeof previewEvalPlanBriefInputSchema>;

/** A scaffold or gym preview. Both take the same two fields. */
export const previewEvalPlanFilesInputSchema = z
  .object({
    gym_id: z.string().nullable().optional(),
    world: z.enum(["captured", "invented"]).nullable().optional(),
  })
  .strict();
export type PreviewEvalPlanFilesInput = z.infer<typeof previewEvalPlanFilesInputSchema>;

/** A rendered handoff brief. The service returns it under `brief`. */
export const evalPlanBriefSchema = z
  .object({ format: z.literal(1), brief: z.object({}).passthrough() })
  .passthrough();
export type EvalPlanBrief = z.infer<typeof evalPlanBriefSchema>;

/** Rendered files and their contract. Scaffold and gym previews share this shape. */
export const evalPlanPreviewSchema = z
  .object({
    format: z.literal(1),
    files: z.record(z.string(), z.string()),
    contract: z.object({}).passthrough(),
  })
  .passthrough();
export type EvalPlanPreview = z.infer<typeof evalPlanPreviewSchema>;

/** The service's record of a deletion. */
export const deleteEvalPlanResponseSchema = z
  .object({ format: z.literal(1), deleted: z.string() })
  .passthrough();
export type DeleteEvalPlanResponse = z.infer<typeof deleteEvalPlanResponseSchema>;

/** The shared catalog. */
export async function fetchEvalPlannerCatalog(options?: EvalPlannerOptions): Promise<EvalPlannerCatalog> {
  return evalPlannerCatalogSchema.parse(
    await plannerJson("/refinement/eval-planner/catalog", "GET", undefined, options?.signal),
  );
}

/** One page of the catalog under the service's filters. */
export async function searchEvalPlannerCatalog(
  input: EvalPlannerSearchInput,
  options?: EvalPlannerOptions,
): Promise<EvalPlannerSearch> {
  const filters = evalPlannerSearchInputSchema.parse(input);
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) {
    if (value !== undefined) params.set(key, String(value));
  }
  const query = params.toString();
  const path = `/refinement/eval-planner/catalog/search${query ? `?${query}` : ""}`;
  return evalPlannerSearchSchema.parse(await plannerJson(path, "GET", undefined, options?.signal));
}

/** The caller's drafts, in the order the service lists them. */
export async function fetchEvalPlans(options?: EvalPlannerOptions): Promise<EvalPlansResponse> {
  return evalPlansResponseSchema.parse(
    await plannerJson("/refinement/eval-planner/plans", "GET", undefined, options?.signal),
  );
}

/** One stored draft and the version an edit must send back. */
export async function fetchEvalPlan(planId: string, options?: EvalPlannerOptions): Promise<EvalPlanDetail> {
  return evalPlanDetailSchema.parse(
    await plannerJson(planPath(planId), "GET", undefined, options?.signal),
  );
}

/** A new draft. */
export async function createEvalPlan(
  input: CreateEvalPlanInput,
  options?: EvalPlannerOptions,
): Promise<EvalPlanDetail> {
  const body = createEvalPlanInputSchema.parse(input);
  return evalPlanDetailSchema.parse(
    await plannerJson("/refinement/eval-planner/plans", "POST", body, options?.signal),
  );
}

/** Scan the selected repositories again and return the updated draft. */
export async function rescanEvalPlan(
  planId: string,
  input: RescanEvalPlanInput,
  options?: EvalPlannerOptions,
): Promise<EvalPlanDetail> {
  const body = rescanEvalPlanInputSchema.parse(input);
  return evalPlanDetailSchema.parse(
    await plannerJson(planPath(planId, "/rescan"), "POST", body, options?.signal),
  );
}

/** The draft after the service merges these fields over its own. */
export async function updateEvalPlan(
  planId: string,
  input: EvalPlanUpdateInput,
  options?: EvalPlannerOptions,
): Promise<EvalPlanDetail> {
  const body = evalPlanUpdateInputSchema.parse(input);
  return evalPlanDetailSchema.parse(
    await plannerJson(planPath(planId, "/update"), "POST", body, options?.signal),
  );
}

/** Imported sessions for one owned workflow. */
export async function searchEvalPlannerTraces(
  params: EvalPlannerTracesParams,
  options?: EvalPlannerOptions,
): Promise<EvalPlannerTraces> {
  const filters = evalPlannerTracesParamsSchema.parse(params);
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) {
    if (value !== undefined) query.set(key, String(value));
  }
  return evalPlannerTracesSchema.parse(
    await plannerJson(`/refinement/eval-planner/traces?${query}`, "GET", undefined, options?.signal),
  );
}

/** The draft after the service applies this scope. */
export async function scopeEvalPlan(
  planId: string,
  input: ScopeEvalPlanInput,
  options?: EvalPlannerOptions,
): Promise<EvalPlanDetail> {
  const body = scopeEvalPlanInputSchema.parse(input);
  return evalPlanDetailSchema.parse(
    await plannerJson(planPath(planId, "/scope"), "POST", body, options?.signal),
  );
}

/** The draft after the service recomputes its conversion. */
export async function convertEvalPlan(
  planId: string,
  input: ConvertEvalPlanInput,
  options?: EvalPlannerOptions,
): Promise<EvalPlanDetail> {
  const body = convertEvalPlanInputSchema.parse(input);
  return evalPlanDetailSchema.parse(
    await plannerJson(planPath(planId, "/convert"), "POST", body, options?.signal),
  );
}

/** The draft after the service records this check. */
export async function recordEvalPlanCheck(
  planId: string,
  input: RecordEvalPlanCheckInput,
  options?: EvalPlannerOptions,
): Promise<EvalPlanDetail> {
  const body = recordEvalPlanCheckInputSchema.parse(input);
  return evalPlanDetailSchema.parse(
    await plannerJson(planPath(planId, "/checks"), "POST", body, options?.signal),
  );
}

/**
 * A handoff brief rendered without saving.
 * No body is sent when the caller passes none, so the service keeps its default stage.
 */
export async function previewEvalPlanBrief(
  planId: string,
  input?: PreviewEvalPlanBriefInput,
  options?: EvalPlannerOptions,
): Promise<EvalPlanBrief> {
  const body = input === undefined ? undefined : previewEvalPlanBriefInputSchema.parse(input);
  return evalPlanBriefSchema.parse(
    await plannerJson(planPath(planId, "/brief"), "POST", body, options?.signal),
  );
}

/** The builder scaffold rendered without saving. */
export async function previewEvalPlanScaffold(
  planId: string,
  input?: PreviewEvalPlanFilesInput,
  options?: EvalPlannerOptions,
): Promise<EvalPlanPreview> {
  const body = input === undefined ? undefined : previewEvalPlanFilesInputSchema.parse(input);
  return evalPlanPreviewSchema.parse(
    await plannerJson(planPath(planId, "/scaffold-preview"), "POST", body, options?.signal),
  );
}

/** Gym files rendered without saving. */
export async function previewEvalPlanGym(
  planId: string,
  input?: PreviewEvalPlanFilesInput,
  options?: EvalPlannerOptions,
): Promise<EvalPlanPreview> {
  const body = input === undefined ? undefined : previewEvalPlanFilesInputSchema.parse(input);
  return evalPlanPreviewSchema.parse(
    await plannerJson(planPath(planId, "/gym-preview"), "POST", body, options?.signal),
  );
}

/** The service's record of the deletion. */
export async function deleteEvalPlan(
  planId: string,
  input: DeleteEvalPlanInput,
  options?: EvalPlannerOptions,
): Promise<DeleteEvalPlanResponse> {
  const body = deleteEvalPlanInputSchema.parse(input);
  return deleteEvalPlanResponseSchema.parse(
    await plannerJson(planPath(planId, "/delete"), "POST", body, options?.signal),
  );
}

import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

import { DatasetRequestError, errorDetail } from "./dataset-client";

// The hosted Eval Planner's records become front-end types here (ADR-0134).
// The proxy answers dict[str, Any] and checks only the address, so a record keeps every key it arrived with.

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

/** A blank draft. Scope and goal text belong to the scope and convert actions. */
export const createEvalPlanInputSchema = z
  .object({
    request_id: z.string(),
    name: z.string(),
    description: z.string().optional(),
    base_gym: z.string().nullable().optional(),
  })
  .strict();
export type CreateEvalPlanInput = z.infer<typeof createEvalPlanInputSchema>;

/** A confirmed deletion of the version the owner read. */
export const deleteEvalPlanInputSchema = z
  .object({
    request_id: z.string(),
    expected_version: z.number().int().nonnegative(),
    confirm: z.literal(true),
  })
  .strict();
export type DeleteEvalPlanInput = z.infer<typeof deleteEvalPlanInputSchema>;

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

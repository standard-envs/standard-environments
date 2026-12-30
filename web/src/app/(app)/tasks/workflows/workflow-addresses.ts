const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Return whether *value* matches a canonical 8-4-4-4-12 UUID. */
export function isUuid(value: string): boolean {
  return UUID_PATTERN.test(value);
}

/** Lowercase a canonical 8-4-4-4-12 hex UUID while keeping non-UUID identifiers exact. */
export function canonicalUuid(value: string): string {
  return isUuid(value) ? value.toLowerCase() : value;
}

/** Where a workflow's page is. */
export function workflowHref(workflowId: string): string {
  return `/tasks/workflows/${workflowId}`;
}

/** Where a workflow's event log is: the second view of its page. */
export function workflowLogHref(workflowId: string): string {
  return `${workflowHref(workflowId)}?view=log`;
}

/** Where one lane's runs are, under its workflow's page. */
export function workflowLaneHref(workflowId: string, lane: string): string {
  return `${workflowHref(workflowId)}/lanes/${encodeURIComponent(lane)}`;
}

/** Where one run's page is, under its workflow's. */
export function workflowRunHref(workflowId: string, runId: string): string {
  return `${workflowHref(workflowId)}/runs/${runId}`;
}

/** Where the admins read one run collected of somebody's refinement job. */
export function collectedRunHref(workflowId: string, runId: string): string {
  return `/tasks/refinement-sessions/${workflowId}/runs/${runId}`;
}

/** Fixed query marker for round plans opened from Refinements. */
export const REFINEMENTS_PLAN_SOURCE = "refinements";

/** Match a workflow round plan route built by `workflowRoundHref`. */
const ROUND_PLAN_PATH = /^\/tasks\/workflows\/[^/]+\/rounds\/[^/]+\/?$/;

/** Return whether *pathname* is a workflow round plan page. */
export function isWorkflowRoundPath(pathname: string): boolean {
  return ROUND_PLAN_PATH.test(pathname);
}

/** Where the plan of one of a workflow's rounds is, optionally marked as opened from Refinements. */
export function workflowRoundHref(workflowId: string, roundId: string, from?: typeof REFINEMENTS_PLAN_SOURCE): string {
  const path = `${workflowHref(workflowId)}/rounds/${roundId}`;
  return from === REFINEMENTS_PLAN_SOURCE ? `${path}?from=${REFINEMENTS_PLAN_SOURCE}` : path;
}

/** Where a custom refinement of a workflow is started. */
export function workflowRefineHref(workflowId: string): string {
  return `${workflowHref(workflowId)}/refine`;
}

/** Where the form that starts an eval of one round is, optionally seeded from a saved map. */
export function evalFormHref(workflowId: string, roundId: string, mapEvalId?: string): string {
  const path = `${workflowRoundHref(workflowId, roundId)}/eval`;
  return mapEvalId === undefined ? path : `${path}?map=${encodeURIComponent(mapEvalId)}`;
}

/** Where a workflow's settings are, or those of one of its lanes. */
export function workflowSettingsHref(workflowId: string, lane?: string): string {
  const path = `${workflowHref(workflowId)}/settings`;
  return lane === undefined ? path : `${path}?lane=${encodeURIComponent(lane)}`;
}

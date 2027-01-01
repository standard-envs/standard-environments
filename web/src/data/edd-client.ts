import { z } from "zod";

import { datasetJson, DatasetRequestError } from "./dataset-client";

// The hosted EDD whiteboard's records become front-end types here (ADR-0133).
// The proxy answers dict[str, Any] and checks only the address, so a record keeps every key it arrived with.

/** What is safe in the proxy's address. How long an id may be is the service's rule. */
const BOARD_ID_RE = /^[a-z0-9][a-z0-9_-]*$/;
const REPO_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;

/** The proxy answers 422 for a port base outside this before it calls the service. */
const portBaseSchema = z.number().int().min(1024).max(64500);

/** Whether a board can have this id, which also makes it safe to put in a shell command. */
export function isEddBoardId(boardId: string): boolean {
  return BOARD_ID_RE.test(boardId);
}

/**
 * A board id the proxy will forward.
 * Throws the 404 the proxy answers for anything else, before the request.
 */
export function assertEddBoardId(boardId: string): string {
  if (!isEddBoardId(boardId)) {
    throw new DatasetRequestError(
      `invalid board id ${JSON.stringify(boardId)}; use lowercase letters, digits, '-' or '_'`,
      404,
    );
  }
  return boardId;
}

/** A repository id the proxy will forward, or an error before the request. */
export function assertEddRepoId(repoId: string): string {
  if (!REPO_ID_RE.test(repoId)) {
    throw new Error(`invalid repository id ${JSON.stringify(repoId)}`);
  }
  return repoId;
}

/** The address of one board, rejected before the request when the id is not forwardable. */
function boardPath(boardId: string, tail = ""): string {
  return `/refinement/edd/boards/${encodeURIComponent(assertEddBoardId(boardId))}${tail}`;
}

export const eddTemplateSchema = z
  .object({
    id: z.string(),
    name: z.string(),
    agent_pattern: z.string().optional(),
    framework: z.string().optional(),
    summary: z.string().optional(),
  })
  .passthrough();
export type EddTemplate = z.infer<typeof eddTemplateSchema>;

export const eddTemplatesResponseSchema = z
  .object({ templates: z.array(eddTemplateSchema) })
  .passthrough();
export type EddTemplatesResponse = z.infer<typeof eddTemplatesResponseSchema>;

export const eddBoardSummarySchema = z
  .object({
    id: z.string(),
    name: z.string(),
    updated_at: z.string().nullable().optional(),
  })
  .passthrough();
export type EddBoardSummary = z.infer<typeof eddBoardSummarySchema>;

export const eddBoardsResponseSchema = z
  .object({ boards: z.array(eddBoardSummarySchema) })
  .passthrough();
export type EddBoardsResponse = z.infer<typeof eddBoardsResponseSchema>;

/** A stored board. Unnamed keys survive so an update sends the server's own fields back. */
export const eddBoardSchema = z
  .object({
    id: z.string(),
    name: z.string(),
    schema_version: z.number(),
  })
  .passthrough();
export type EddBoard = z.infer<typeof eddBoardSchema>;

/** Fields sent over a stored board. The service merges them, then rebuilds the rest. */
export const eddBoardUpdateInputSchema = eddBoardSchema.partial().passthrough();
export type EddBoardUpdateInput = z.infer<typeof eddBoardUpdateInputSchema>;

export const createEddBoardInputSchema = z
  .object({
    id: z.string().nullable().optional(),
    name: z.string().optional(),
    goal: z.string().optional(),
    template_id: z.string().nullable().optional(),
    template_repo: z.string().nullable().optional(),
  })
  .strict();
export type CreateEddBoardInput = z.infer<typeof createEddBoardInputSchema>;

export const eddRepoRoleSchema = z.enum(["target_repo", "template", "legacy_agent", "recon_notes"]);
export type EddRepoRole = z.infer<typeof eddRepoRoleSchema>;

export const scanEddRepoInputSchema = z.object({
  repo_source_id: z.string().uuid(),
  folder: z.string().nullable().optional(),
  ref: z.string().nullable().optional(),
  role: eddRepoRoleSchema.nullable().optional(),
  notes: z.string().optional(),
}).strict();
export type ScanEddRepoInput = z.infer<typeof scanEddRepoInputSchema>;

export const generateEddBoardInputSchema = z.object({
  repos: z.array(scanEddRepoInputSchema).min(1),
  include_agent_placeholder: z.boolean().optional(),
}).strict();
export type GenerateEddBoardInput = z.infer<typeof generateEddBoardInputSchema>;

export const logEddIterationInputSchema = z
  .object({
    phase: z.string().optional(),
    model_used: z.string().optional(),
    summary: z.string().optional(),
    what_broke: z.string().optional(),
    fix_plan: z.string().optional(),
    path_results: z.record(z.string(), z.string()).nullable().optional(),
    linked_eval_id: z.string().nullable().optional(),
    linked_session_id: z.string().nullable().optional(),
    linked_state_pack_id: z.string().nullable().optional(),
  })
  .strict();
export type LogEddIterationInput = z.infer<typeof logEddIterationInputSchema>;

export const eddBriefStageSchema = z.enum([
  "seed_world",
  "design_and_build",
  "analyze_local",
  "run_and_debug",
  "graduate_to_eval",
]);
export type EddBriefStage = z.infer<typeof eddBriefStageSchema>;

export const eddBriefResponseSchema = z
  .object({
    board_id: z.string(),
    stage: eddBriefStageSchema,
    title: z.string(),
    summary: z.string(),
    markdown: z.string(),
  })
  .passthrough();
export type EddBriefResponse = z.infer<typeof eddBriefResponseSchema>;

/** A candidate board. The proxy forwards every field, and checks port_base itself. */
export const validateEddBoardInputSchema = z
  .object({ port_base: portBaseSchema.nullable().optional() })
  .passthrough();
export type ValidateEddBoardInput = z.infer<typeof validateEddBoardInputSchema>;

export const eddValidationResultSchema = z
  .object({
    ok: z.boolean(),
    verdict: z.string(),
    checks: z.array(z.object({}).passthrough()),
  })
  .passthrough();
export type EddValidationResult = z.infer<typeof eddValidationResultSchema>;

export const eddScaffoldPreviewInputSchema = z
  .object({ port_base: portBaseSchema.nullable().optional() })
  .strict();
export type EddScaffoldPreviewInput = z.infer<typeof eddScaffoldPreviewInputSchema>;

/** The scaffold preview. The hosted service's own keys pass through. */
export const eddScaffoldPreviewResponseSchema = z.object({}).passthrough();
export type EddScaffoldPreviewResponse = z.infer<typeof eddScaffoldPreviewResponseSchema>;

export const deleteEddBoardResponseSchema = z
  .object({ deleted: z.string() })
  .passthrough();
export type DeleteEddBoardResponse = z.infer<typeof deleteEddBoardResponseSchema>;

/** The service's architecture templates. */
export async function fetchEddTemplates(signal?: AbortSignal): Promise<EddTemplatesResponse> {
  return eddTemplatesResponseSchema.parse(await datasetJson("/refinement/edd/templates", signal));
}

/** The caller's boards, newest first as the service lists them. */
export async function fetchEddBoards(signal?: AbortSignal): Promise<EddBoardsResponse> {
  return eddBoardsResponseSchema.parse(await datasetJson("/refinement/edd/boards", signal));
}

/** One stored board. */
export async function fetchEddBoard(boardId: string, signal?: AbortSignal): Promise<EddBoard> {
  return eddBoardSchema.parse(await datasetJson(boardPath(boardId), signal));
}

/** A new board. The service checks the id and answers 422 when it refuses one. */
export async function createEddBoard(input: CreateEddBoardInput): Promise<EddBoard> {
  const body = createEddBoardInputSchema.parse(input);
  return eddBoardSchema.parse(
    await datasetJson("/refinement/edd/boards", undefined, false, "POST", body),
  );
}

/** Attach or refresh a connected repository on a board. */
export async function scanEddRepo(boardId: string, input: ScanEddRepoInput): Promise<EddBoard> {
  const body = scanEddRepoInputSchema.parse(input);
  return eddBoardSchema.parse(
    await datasetJson(boardPath(boardId, "/repos/scan-repo"), undefined, false, "POST", body),
  );
}

/** Generate a board from connected repositories. */
export async function generateEddBoard(boardId: string, input: GenerateEddBoardInput): Promise<EddBoard> {
  const body = generateEddBoardInputSchema.parse(input);
  return eddBoardSchema.parse(
    await datasetJson(boardPath(boardId, "/generate"), undefined, false, "POST", body),
  );
}

/** Remove one repository from a board. */
export async function removeEddRepo(boardId: string, repoId: string): Promise<EddBoard> {
  const tail = `/repos/${encodeURIComponent(assertEddRepoId(repoId))}`;
  return eddBoardSchema.parse(await datasetJson(boardPath(boardId, tail), undefined, false, "DELETE"));
}

/** The board after the service merges these fields over its own. */
export async function updateEddBoard(
  boardId: string,
  updates: EddBoardUpdateInput,
): Promise<EddBoard> {
  const body = eddBoardUpdateInputSchema.parse(updates);
  if (body.id !== undefined && body.id !== boardId) {
    throw new Error(`board id ${JSON.stringify(body.id)} does not match ${JSON.stringify(boardId)}`);
  }
  return eddBoardSchema.parse(
    await datasetJson(boardPath(boardId), undefined, false, "PUT", body),
  );
}

/** The service's record of the deletion. */
export async function deleteEddBoard(boardId: string): Promise<DeleteEddBoardResponse> {
  return deleteEddBoardResponseSchema.parse(
    await datasetJson(boardPath(boardId), undefined, false, "DELETE"),
  );
}

/** The board after the service appends the iteration. */
export async function logEddIteration(
  boardId: string,
  input: LogEddIterationInput,
): Promise<EddBoard> {
  const body = logEddIterationInputSchema.parse(input);
  return eddBoardSchema.parse(
    await datasetJson(boardPath(boardId, "/iterations"), undefined, false, "POST", body),
  );
}

/** A stage brief. Nothing is stored. */
export async function previewEddBrief(
  boardId: string,
  stage: EddBriefStage,
): Promise<EddBriefResponse> {
  const body = { stage: eddBriefStageSchema.parse(stage) };
  return eddBriefResponseSchema.parse(
    await datasetJson(boardPath(boardId, "/brief"), undefined, false, "POST", body),
  );
}

/** The service's validation of the stored board, or of the candidate sent. */
export async function validateEddBoard(
  boardId: string,
  input?: ValidateEddBoardInput,
): Promise<EddValidationResult> {
  const body = validateEddBoardInputSchema.parse(input ?? {});
  return eddValidationResultSchema.parse(
    await datasetJson(boardPath(boardId, "/validate"), undefined, false, "POST", body),
  );
}

/** A scaffold preview. Nothing is stored. An omitted port base goes as an empty object. */
export async function previewEddScaffold(
  boardId: string,
  input?: EddScaffoldPreviewInput,
): Promise<EddScaffoldPreviewResponse> {
  const body = eddScaffoldPreviewInputSchema.parse(input ?? {});
  return eddScaffoldPreviewResponseSchema.parse(
    await datasetJson(boardPath(boardId, "/scaffold-preview"), undefined, false, "POST", body),
  );
}

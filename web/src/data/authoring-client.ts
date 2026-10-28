import { evaluationModeSchema } from "@/lib/evaluation-mode";
import { z } from "zod";

import type {
  AppRef,
  AuthorRunStatus,
  AuthoringDocument,
  CriteriaSet,
  GateCheck,
  JsonValue,
  Task,
  TaskGateEvidence,
  TaskState,
  TaskVisibility,
} from "@/contracts";

import { API_BASE_URL } from "@/lib/api-base";

const uuid = z.string().uuid();
const digest = z.string().regex(/^sha256:[0-9a-f]{64}$/);
const reviewState = z.enum([
  "draft",
  "validated",
  "submitted",
  "in_review",
  "changes_requested",
  "accepted",
  "rejected",
]);
const authorRunStatus = z.enum([
  "not_applicable",
  "not_run",
  "running",
  "failed",
  "completed",
]);

export const gateWireSchema = z.object({
  nop_reward: z.number().nullable(),
  oracle_reward: z.number().nullable(),
  nop_exceptions: z.number().int().nonnegative().nullable(),
  oracle_exceptions: z.number().int().nonnegative().nullable(),
  /* String, not enum: a stale enum mirror crashed the task page on any
     real gate error; the UI maps known codes, shows unknown verbatim. */
  gate_error: z.string().nullable(),
  canary_present: z.boolean(),
  schema_valid: z.boolean(),
  quality_check_passed: z.boolean(),
  checked_at: z.string().datetime({ offset: true }).nullable(),
  passed: z.boolean(),
  outcome: z.enum([
    "void",
    "not_run",
    "nop_positive",
    "oracle_below_one",
    "checks_failed",
    "passing",
  ]),
  rungs: z
    .array(
      z.object({
        rung: z.enum(["nop", "oracle", "check"]),
        status: z.enum(["not_run", "pending", "running", "pass", "fail", "void"]),
        job_id: uuid.nullable(),
        trial_id: uuid.nullable(),
        environment: z.string().min(1).nullable().optional(),
        region: z.string().min(1).nullable().optional(),
      }),
    )
    .default([]),
  quality_report: z
    .object({
      trial_id: uuid,
      agent: z.string().min(1),
      model: z.string().min(1),
      criteria: z.array(
        z.object({
          id: z.string().min(1),
          outcome: z.enum(["pass", "fail", "not_applicable"]),
          explanation: z.string().min(1).nullable(),
        }),
      ),
    })
    .nullable()
    .default(null),
});

const taskWireSchema = z.object({
  evaluation_mode: evaluationModeSchema.default("scored"),
  task_id: uuid,
  org: z.string().min(1),
  name: z.string().min(1),
  archive_digest: digest.nullable().optional(),
  version: z.number().int().positive(),
  digest,
  state: reviewState,
  provenance: z.enum(["contributed", "benchmark_reference"]),
  visibility: z.enum([
    "private",
    "shared",
    "collaborative",
    "rfq_submitted",
    "benchmark",
    "listed",
  ]),
  contributor_id: z.string().min(1),
  can_save_private: z.boolean().optional(),
  can_run: z.boolean().optional(),
  title: z.string().min(1),
  domain: z.string().min(1).nullable(),
  category: z.string().min(1).nullable().optional().default(null),
  tags: z.array(z.string()).optional().default([]),
  task_format_version: z.string().nullable(),
  profile_version: z.string().nullable(),
  app_slugs: z.array(z.string().min(1)),
  created_at: z.string().datetime({ offset: true }),
  validity_gate: gateWireSchema.nullable().default(null),
  author_run_status: authorRunStatus.nullable().optional().default(null),
});

const revisionWireSchema = z.object({
  revision_id: uuid,
  sequence: z.number().int().positive(),
  manifest_digest: digest,
  harbor_digest: digest,
});

const draftWireSchema = z.object({
  draft_id: uuid,
  base_task_id: uuid.nullable(),
  org: z.string().min(1),
  name: z.string().min(1),
  current: revisionWireSchema,
});

const draftDetailWireSchema = draftWireSchema.extend({
  forked_from_digest: digest.nullable().optional(),
  contributor_id: z.string().min(1),
  updated_at: z.string().datetime({ offset: true }),
  state: reviewState,
  submission_id: uuid.nullable().optional(),
  author_run_status: authorRunStatus,
});

const draftGateWireSchema = revisionWireSchema.extend({
  draft_id: uuid,
  validity_gate: gateWireSchema.extend({ revision_id: uuid }).nullable().default(null),
});

const fileWireSchema = z.object({
  revision_id: uuid,
  path: z.string().min(1),
  content: z.string(),
});

const verifierMode = z.enum(["shared", "separate"]);

/** The workspace read's `verifier_modes`: Harbor's resolution for the task and each step. */
export const verifierModesWireSchema = z.object({
  task: verifierMode,
  steps: z.array(verifierMode),
});

/** Any JSON value, typed as the contract's `JsonValue`. */
export const jsonValue: z.ZodType<JsonValue> = z.lazy(() =>
  z.union([
    z.string(),
    z.number(),
    z.boolean(),
    z.null(),
    z.array(jsonValue),
    z.record(z.string(), jsonValue),
  ]),
);

const rubricWireSchema = z.object({
  type: z.enum(["binary", "likert", "numeric"]),
  judge: z.string(),
  prompt: z.string(),
  files: z.array(z.string()),
  negated: z.boolean(),
  optional: z.boolean(),
});

export const criteriaWireSchema = z.object({
  rubric_documents: z.array(z.object({ path: z.string(), content: z.string() })).default([]),
  revision_id: uuid,
  aggregation: z.enum([
    "weighted_mean",
    "all_pass",
    "any_pass",
    "threshold",
    "required_pass",
    "reported",
  ]),
  criteria: z.array(
    z.object({
      id: z.string().min(1),
      statement: z.string(),
      kind: z.enum(["programmatic", "judge"]),
      path: z.string().min(1),
      dimension: z.string(),
      function: z.string().min(1),
      config: z.record(z.string(), jsonValue),
      weight: z.number().finite(),
      rubric: rubricWireSchema.nullable(),
      shared: z.boolean(),
      editable: z.boolean().default(true),
    }),
  ),
});
const taskCriteriaWireSchema = criteriaWireSchema.omit({ revision_id: true });

export const draftWorkspaceWireSchema = z.object({
  draft: draftDetailWireSchema,
  parent_task_id: uuid.nullable(),
  revision_id: uuid,
  sequence: z.number().int().positive(),
  manifest_digest: digest,
  harbor_digest: digest,
  forked_from_digest: digest.nullable(),
  instruction: z.string(),
  task_toml: z.string(),
  app_slugs: z.array(z.string().min(1)),
  base_image_id: uuid.nullable(),
  criteria: taskCriteriaWireSchema,
  estimated_usd: z.number().nonnegative(),
  active_job_id: uuid.nullable(),
  active_job_status: z.string().nullable(),
  active_live_trial_ids: z.array(z.string()),
  validity_gate: gateWireSchema.nullable().default(null),
  config: z.record(z.string(), jsonValue).default({}),
  tree: z.object({
    entries: z.array(
      z.object({
        path: z.string().min(1),
        directory: z.boolean(),
        digest: z.string().nullable(),
        size_bytes: z.number().int().nonnegative().nullable(),
      }),
    ),
    total: z.number().int().nonnegative(),
    limit: z.number().int().nonnegative(),
    offset: z.number().int().nonnegative(),
  }).default({ entries: [], total: 0, limit: 0, offset: 0 }),
  diagnostics: z.array(
    z.object({
      severity: z.enum(["error", "warning", "info"]),
      code: z.string(),
      message: z.string(),
      config_path: z.array(z.union([z.string(), z.number().int()])).nullable(),
      file_path: z.string().nullable(),
      source: z.enum(["harbor", "ge_profile", "provider", "authoring"]),
    }),
  ).default([]),
  schema_digest: digest.default(`sha256:${"0".repeat(64)}`),
  continue_until_budget: z.boolean().nullable().default(null),
});

export type DraftWorkspaceWire = z.infer<typeof draftWorkspaceWireSchema>;

export function assertDraftWorkspaceCoherence(
  wire: DraftWorkspaceWire,
  expectedDraftId: string,
): void {
  const current = wire.draft.current;
  if (
    wire.draft.draft_id !== expectedDraftId ||
    current.revision_id !== wire.revision_id ||
    current.sequence !== wire.sequence ||
    current.manifest_digest !== wire.manifest_digest ||
    current.harbor_digest !== wire.harbor_digest ||
    (wire.draft.forked_from_digest ?? null) !== wire.forked_from_digest
  ) {
    throw new Error("Draft workspace response is not one coherent revision");
  }
}

const appSelectionBaseImagesWireSchema = z.object({
  items: z.array(
    z.object({
      image_id: uuid,
      reference: z.string().min(1),
      origin: z.enum(["imported", "platform", "composed"]),
    }),
  ),
});

const catalogAppsWireSchema = z.object({
  items: z.array(
    z.object({
      app_id: uuid,
      slug: z.string().min(1),
      name: z.string().min(1),
      description: z.string().nullable(),
      version: z.string().min(1),
      domains: z.array(z.string().min(1)),
      tools: z.array(
        z.object({
          name: z.string().min(1),
          description: z.string().nullable(),
          is_destructive: z.boolean(),
        }),
      ),
      credentials: z.array(
        z.object({
          env_var: z.string().min(1),
          description: z.string().nullable(),
          required: z.boolean(),
          third_party_api: z.boolean(),
        }),
      ),
      is_stateful: z.boolean(),
    }),
  ),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
});

const draftAppSelectionWireSchema = z.object({
  draft: draftWireSchema,
  selection: z.object({ app_slugs: z.array(z.string().min(1)) }),
  build: z.object({
    status: z.enum(["ready", "pending", "failed"]),
    spec_digest: digest.nullable(),
    image: z.string().min(1),
    error: z.string().nullable(),
  }),
});

export interface AppSelectionBaseImage {
  readonly imageId: string;
  readonly reference: string;
  readonly origin: "imported" | "platform" | "composed";
}

export interface AppSelectionCatalogApp {
  readonly appId: string;
  readonly slug: string;
  readonly name: string;
  readonly description: string | null;
  readonly version: string;
  readonly domains: readonly string[];
  readonly tools: readonly {
    readonly name: string;
    readonly description: string | null;
    readonly isDestructive: boolean;
  }[];
  readonly credentials: readonly {
    readonly envVar: string;
    readonly description: string | null;
    readonly required: boolean;
    readonly thirdPartyApi: boolean;
  }[];
  readonly isStateful: boolean;
}

export interface AppSelectionCatalog {
  readonly baseImages: readonly AppSelectionBaseImage[];
  readonly apps: readonly AppSelectionCatalogApp[];
}

export interface AuthoringWorkspace {
  readonly draftId: string;
  readonly revisionId: string;
  readonly task: Task;
  readonly criteria: CriteriaSet;
}

export interface DraftAuthoringWorkspace {
  readonly kind: "draft";
  readonly draftId: string;
  readonly revisionId: string;
  readonly sequence: number;
  /** The revision's whole-tree manifest; a fresh draft's equals its task's archive digest. */
  readonly manifestDigest: string;
  readonly org: string;
  readonly name: string;
  readonly state: TaskState;
  readonly authorRunStatus: AuthorRunStatus;
  readonly contributorId: string;
  readonly updatedAt: string;
  readonly digest: string;
  readonly parentTaskId: string | null;
  /** The task this draft edits into its next version; null for a new task. */
  readonly baseTaskId: string | null;
  readonly forkedFromDigest: string | null;
  readonly document: AuthoringDocument;
  readonly apps: readonly AppRef[];
  readonly baseImageId: string | null;
  readonly criteria: CriteriaSet;
  readonly gate: readonly GateCheck[];
  readonly gatePassed: boolean;
  readonly taskToml: string;
  readonly config: Readonly<Record<string, JsonValue>>;
  readonly tree: readonly AuthoringTreeEntry[];
  readonly diagnostics: readonly AuthoringDiagnostic[];
  readonly schemaDigest: string;
  /** The launch toggle's default from task.toml; null when that file is invalid. */
  readonly continueUntilBudget: boolean | null;
}

export interface AuthoringTreeEntry {
  readonly path: string;
  readonly directory: boolean;
  readonly digest: string | null;
  readonly sizeBytes: number | null;
}

export interface AuthoringDiagnostic {
  readonly severity: "error" | "warning" | "info";
  readonly code: string;
  readonly message: string;
  readonly configPath: readonly (string | number)[] | null;
  readonly filePath: string | null;
  readonly source: "harbor" | "ge_profile" | "provider" | "authoring";
}

export type AuthoringConfigOperation = {
  readonly op: "set" | "remove" | "insert" | "move" | "delete";
  readonly path: readonly (string | number)[];
  readonly value?: JsonValue | null;
  readonly index?: number;
  readonly from_index?: number;
};

export type AuthoringFileMutation = {
  readonly op: "write_text" | "delete";
  readonly path: string;
  readonly content?: string;
  readonly mode?: "0644" | "0755";
};

export interface AuthoringTaskSchema {
  readonly harborVersion: string;
  readonly schemaVersion: string;
  readonly schemaDigest: string;
  readonly root: Record<string, JsonValue>;
}

export interface AuthoringPreview {
  readonly taskToml: string;
  readonly config: Readonly<Record<string, JsonValue>>;
  readonly diagnostics: readonly AuthoringDiagnostic[];
  readonly valid: boolean;
  readonly wouldChange: boolean;
}

export async function loadDraftAuthoringWorkspace(
  draftId: string,
  signal: AbortSignal,
): Promise<DraftAuthoringWorkspace> {
  const wire = draftWorkspaceWireSchema.parse(
    await authoringJson(`/drafts/${draftId}/workspace`, { signal }),
  );
  assertDraftWorkspaceCoherence(wire, draftId);
  return {
    kind: "draft",
    draftId: wire.draft.draft_id,
    revisionId: wire.revision_id,
    sequence: wire.sequence,
    manifestDigest: wire.manifest_digest,
    org: wire.draft.org,
    name: wire.draft.name,
    state: wire.draft.state,
    authorRunStatus: wire.draft.author_run_status,
    contributorId: wire.draft.contributor_id,
    updatedAt: wire.draft.updated_at,
    digest: wire.harbor_digest,
    parentTaskId: wire.parent_task_id,
    baseTaskId: wire.draft.base_task_id,
    forkedFromDigest: wire.forked_from_digest,
    document: { instruction: wire.instruction },
    apps: wire.app_slugs.map((slug) => ({ id: slug, name: slug })),
    baseImageId: wire.base_image_id,
    criteria: mapCriteria({ ...wire.criteria, revision_id: wire.revision_id }),
    gate: gateChecks(wire.validity_gate),
    gatePassed: wire.validity_gate?.passed ?? false,
    taskToml: wire.task_toml,
    config: wire.config,
    tree: wire.tree.entries.map((entry) => ({
      path: entry.path,
      directory: entry.directory,
      digest: entry.digest,
      sizeBytes: entry.size_bytes,
    })),
    diagnostics: wire.diagnostics.map(mapAuthoringDiagnostic),
    schemaDigest: wire.schema_digest,
    continueUntilBudget: wire.continue_until_budget,
  };
}

export async function submitDraftForReview(
  workspace: Pick<DraftAuthoringWorkspace, "draftId" | "revisionId">,
): Promise<void> {
  await authoringJson("/review/submissions", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      draft_id: workspace.draftId,
      expected_revision_id: workspace.revisionId,
    }),
  });
}

/** Opens (or resumes) the caller's draft of an existing task's next version. */
export async function openTaskDraft(taskId: string, signal?: AbortSignal): Promise<string> {
  const wire = draftWireSchema.parse(
    await authoringJson(`/tasks/${taskId}/drafts`, { method: "POST", signal }),
  );
  return wire.draft_id;
}

/** Visibilities only review reaches; an edit of a task holding one is submitted. */
export const REVIEWED_VISIBILITIES: ReadonlySet<TaskVisibility> = new Set<TaskVisibility>([
  "rfq_submitted",
  "benchmark",
  "listed",
]);

/** Whether a draft's base is the caller's own private task, which saves without review. */
export async function fetchDraftBase(
  taskId: string,
  signal?: AbortSignal,
): Promise<{ readonly visibility: TaskVisibility; readonly contributorId: string; readonly canSavePrivate?: boolean }> {
  const wire = taskWireSchema.parse(await authoringJson(`/tasks/${taskId}`, { signal }));
  return { visibility: wire.visibility, contributorId: wire.contributor_id, canSavePrivate: wire.can_save_private };
}

/** Mints the private task's next version from this revision; returns its task id. */
export async function savePrivateVersion(
  workspace: Pick<DraftAuthoringWorkspace, "draftId" | "revisionId">,
): Promise<string> {
  const wire = taskWireSchema.parse(
    await authoringJson(`/drafts/${workspace.draftId}/versions`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ expected_revision_id: workspace.revisionId }),
    }),
  );
  return wire.task_id;
}

/** Refused when the task's open draft already holds edits a config save would ship too. */
export class DraftHasChangesError extends Error {
  constructor(readonly draftId: string) {
    super("This task's draft already has unsaved changes. Open the draft to save or discard them first.");
    this.name = "DraftHasChangesError";
  }
}

/**
 * Saves task.toml edits as the task's next private version: the draft path an
 * instruction edit takes (open, compile, save), returning the new task id.
 */
export async function saveTaskConfigEdits(
  task: Pick<Task, "id" | "archiveDigest">,
  schemaDigest: string,
  operations: readonly AuthoringConfigOperation[],
  signal?: AbortSignal,
): Promise<string> {
  const abort = signal ?? new AbortController().signal;
  const draftId = await openTaskDraft(task.id, abort);
  const draft = await loadDraftAuthoringWorkspace(draftId, abort);
  // A fresh draft is seeded with the task's archive, and a save mints its manifest as the
  // new task's archive; any other manifest means pending edits, in any file.
  // Refused even when they match these after a failed save: the error links to that
  // draft, whose own Save version finishes the job, and guessing "same edit" could ship
  // someone's changes.
  if (!task.archiveDigest || draft.manifestDigest !== task.archiveDigest) {
    throw new DraftHasChangesError(draftId);
  }
  // From compile on the signal is ignored: leaving the page drops the redirect, not the
  // version the reader asked for, and an aborted POST could still land server-side while
  // leaving the draft compiled but unsaved, which the next save refuses.
  const compiled = await compileDraftAuthoring(draft, schemaDigest, operations, [], new AbortController().signal);
  return savePrivateVersion(compiled);
}

export async function submitTaskForReview(
  taskId: string,
): Promise<void> {
  await authoringJson("/review/submissions", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ task_id: taskId }),
  });
}

const taskSchemaWireSchema = z.object({
  harbor_version: z.string(),
  schema_version: z.string(),
  schema_digest: digest,
  root: z.record(z.string(), jsonValue),
});

const previewWireSchema = z.object({
  task_toml: z.string(),
  config: z.record(z.string(), jsonValue),
  diagnostics: draftWorkspaceWireSchema.shape.diagnostics,
  valid: z.boolean(),
  would_change: z.boolean(),
});

const compileWireSchema = previewWireSchema.omit({
  valid: true,
  would_change: true,
}).extend({ draft: draftWireSchema, changed: z.boolean() });

function mapAuthoringDiagnostic(
  value: z.infer<typeof draftWorkspaceWireSchema>["diagnostics"][number],
): AuthoringDiagnostic {
  return {
    severity: value.severity,
    code: value.code,
    message: value.message,
    configPath: value.config_path,
    filePath: value.file_path,
    source: value.source,
  };
}

export async function loadAuthoringTaskSchema(
  signal: AbortSignal,
): Promise<AuthoringTaskSchema> {
  const wire = taskSchemaWireSchema.parse(
    await authoringJson("/authoring/task-schema", { signal }),
  );
  return {
    harborVersion: wire.harbor_version,
    schemaVersion: wire.schema_version,
    schemaDigest: wire.schema_digest,
    root: wire.root,
  };
}

function compileBody(
  workspace: DraftAuthoringWorkspace,
  schemaDigest: string,
  configOperations: readonly AuthoringConfigOperation[],
  fileMutations: readonly AuthoringFileMutation[],
) {
  return JSON.stringify({
    expected_revision_id: workspace.revisionId,
    schema_digest: schemaDigest,
    config_operations: configOperations,
    file_mutations: fileMutations,
  });
}

export async function previewDraftAuthoring(
  workspace: DraftAuthoringWorkspace,
  schemaDigest: string,
  configOperations: readonly AuthoringConfigOperation[],
  fileMutations: readonly AuthoringFileMutation[],
  signal: AbortSignal,
): Promise<AuthoringPreview> {
  const wire = previewWireSchema.parse(
    await authoringJson(`/drafts/${workspace.draftId}/preview`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: compileBody(workspace, schemaDigest, configOperations, fileMutations),
      signal,
    }),
  );
  return {
    taskToml: wire.task_toml,
    config: wire.config,
    diagnostics: wire.diagnostics.map(mapAuthoringDiagnostic),
    valid: wire.valid,
    wouldChange: wire.would_change,
  };
}

export async function compileDraftAuthoring(
  workspace: DraftAuthoringWorkspace,
  schemaDigest: string,
  configOperations: readonly AuthoringConfigOperation[],
  fileMutations: readonly AuthoringFileMutation[],
  signal: AbortSignal,
): Promise<DraftAuthoringWorkspace> {
  const wire = compileWireSchema.parse(
    await authoringJson(`/drafts/${workspace.draftId}/compile`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: compileBody(workspace, schemaDigest, configOperations, fileMutations),
      signal,
    }),
  );
  const updated = await loadDraftAuthoringWorkspace(
    workspace.draftId,
    signal,
  );
  if (updated.revisionId !== wire.draft.current.revision_id) {
    throw new Error("Compile did not return one coherent revision");
  }
  return updated;
}

export async function loadDraftTextFile(
  workspace: DraftAuthoringWorkspace,
  path: string,
  signal: AbortSignal,
): Promise<string> {
  const wire = fileWireSchema.parse(
    await authoringJson(
      `/drafts/${workspace.draftId}/files/${path.split("/").map(encodeURIComponent).join("/")}`,
      { signal },
    ),
  );
  if (wire.revision_id !== workspace.revisionId || wire.path !== path) {
    throw new Error("File response is not from the loaded revision");
  }
  return wire.content;
}

export async function loadAppSelectionCatalog(
  signal: AbortSignal,
): Promise<AppSelectionCatalog> {
  const appsPromise = (async () => {
    const apps: z.infer<typeof catalogAppsWireSchema>["items"] = [];
    let offset = 0;
    let total = 1;
    while (offset < total) {
      const query = new URLSearchParams({ limit: "200", offset: String(offset) });
      const page = catalogAppsWireSchema.parse(
        await authoringJson(`/catalog/apps?${query}`, { signal }),
      );
      apps.push(...page.items);
      total = page.total;
      if (page.items.length === 0 && offset < total) {
        throw new Error("App catalog pagination made no progress");
      }
      offset += page.items.length;
    }
    return apps;
  })();
  const [bases, catalogApps] = await Promise.all([
    authoringJson("/app-catalog/base-images?origin=platform", {
      signal,
    }).then((payload) => appSelectionBaseImagesWireSchema.parse(payload)),
    appsPromise,
  ]);
  return {
    baseImages: bases.items.map((image) => ({
      imageId: image.image_id,
      reference: image.reference,
      origin: image.origin,
    })),
    apps: catalogApps.map((app) => ({
      appId: app.app_id,
      slug: app.slug,
      name: app.name,
      description: app.description,
      version: app.version,
      domains: app.domains,
      tools: app.tools.map((tool) => ({
        name: tool.name,
        description: tool.description,
        isDestructive: tool.is_destructive,
      })),
      credentials: app.credentials.map((credential) => ({
        envVar: credential.env_var,
        description: credential.description,
        required: credential.required,
        thirdPartyApi: credential.third_party_api,
      })),
      isStateful: app.is_stateful,
    })),
  };
}

export async function replaceDraftAppSelection(
  workspace: DraftAuthoringWorkspace,
  baseImageId: string,
  appIds: readonly string[],
  wireStateDumps: boolean,
  signal: AbortSignal,
): Promise<DraftAuthoringWorkspace> {
  const result = draftAppSelectionWireSchema.parse(
    await authoringJson(`/drafts/${workspace.draftId}/apps`, {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        expected_revision_id: workspace.revisionId,
        base_image_id: baseImageId,
        app_ids: appIds,
        wire_state_dumps: wireStateDumps,
      }),
      signal,
    }),
  );
  if (result.draft.draft_id !== workspace.draftId) {
    throw new Error("App selection returned a different draft");
  }
  const updated = await loadDraftAuthoringWorkspace(
    workspace.draftId,
    signal,
  );
  if (
    updated.revisionId !== result.draft.current.revision_id ||
    updated.apps.map((app) => app.id).join("\0") !==
      result.selection.app_slugs.join("\0")
  ) {
    throw new Error("App selection did not return one coherent revision");
  }
  return updated;
}

export async function writeDraftInstruction(
  workspace: DraftAuthoringWorkspace,
  instruction: string,
  signal: AbortSignal,
): Promise<DraftAuthoringWorkspace> {
  const draft = draftWireSchema.parse(
    await authoringJson(
      `/drafts/${workspace.draftId}/files/instruction.md`,
      {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          expected_revision_id: workspace.revisionId,
          content: instruction,
        }),
        signal,
      },
    ),
  );
  if (draft.draft_id !== workspace.draftId) {
    throw new Error("Draft instruction write returned a different draft");
  }
  const updated = await loadDraftAuthoringWorkspace(
    workspace.draftId,
    signal,
  );
  if (
    updated.revisionId !== draft.current.revision_id ||
    updated.document.instruction !== instruction
  ) {
    throw new Error("Draft instruction write did not return one coherent revision");
  }
  return updated;
}

export interface ForkDraftResult {
  readonly draftId: string;
  readonly revisionId: string;
  readonly org: string;
  readonly name: string;
}

export async function authoringJson(
  path: string,
  init?: RequestInit,
) {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "GET",
    ...init,
    headers: { ...init?.headers },
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const code =
      payload && typeof payload === "object" && "code" in payload
        ? payload.code
        : undefined;
    const currentRevision =
      payload && typeof payload === "object" && "current_revision_id" in payload
        ? uuid.safeParse(payload.current_revision_id)
        : undefined;
    throw new AuthoringRequestError(
      authoringError(payload, response.status),
      response.status,
      typeof code === "string" ? code : undefined,
      currentRevision?.success ? currentRevision.data : undefined,
    );
  }
  return payload;
}

export class AuthoringRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code?: string,
    readonly currentRevisionId?: string,
  ) {
    super(message);
    this.name = "AuthoringRequestError";
  }
}

function authoringError(payload: unknown, status: number): string {
  if (payload && typeof payload === "object" && "detail" in payload) {
    const detail = payload.detail;
    if (typeof detail === "string") return detail;
  }
  return `Authoring request failed with HTTP ${status}`;
}

export interface DraftListEntry {
  readonly draftId: string;
  readonly org: string;
  readonly name: string;
  readonly state: string;
  readonly updatedAt: string;
}

const draftDeletionPreviewSchema = z.object({
  preview_token: z.string(),
  expires_at: z.string().datetime({ offset: true }),
  deletable: z.number().int(),
  later: z.number().int(),
  still_running: z.number().int(),
  held_back: z.number().int(),
  revisions: z.number().int(),
  published_versions: z.array(z.string()),
  published_task_ids: z.array(z.string()),
});

/** What one draft delete confirmation removes, and what waits for a later round. */
export type DraftDeletionPreview = z.infer<typeof draftDeletionPreviewSchema>;

/** Counts what deleting a draft removes; nothing changes until it is confirmed. */
export async function previewDraftDeletion(draftId: string): Promise<DraftDeletionPreview> {
  return draftDeletionPreviewSchema.parse(
    await authoringJson(`/drafts/${draftId}/delete/preview`, { method: "POST" }),
  );
}

const draftDeletionResultSchema = z.object({
  deleted_job_ids: z.array(z.string()),
  failed_job_ids: z.array(z.string()),
  remaining: z.number().int(),
  outcome: z.enum(["deleted", "kept"]),
});

/** Deletes the previewed runs, then the draft once none is left (`kept` until then). */
export async function deleteDraft(
  draftId: string,
  previewToken: string,
): Promise<z.infer<typeof draftDeletionResultSchema>> {
  return draftDeletionResultSchema.parse(
    await authoringJson(`/drafts/${draftId}/delete`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ preview_token: previewToken }),
    }),
  );
}

/* My Tasks' drafts strip. Drafts are private authoring state, never Task
   rows, so the task listing cannot surface them — this endpoint can. */
export async function fetchDraftList(
  signal?: AbortSignal,
): Promise<DraftListEntry[]> {
  const wire = z
    .array(draftDetailWireSchema)
    .parse(await authoringJson(`/drafts`, { signal }));
  return wire.map((draft) => ({
    draftId: draft.draft_id,
    org: draft.org,
    name: draft.name,
    state: draft.state,
    updatedAt: draft.updated_at,
  }));
}

export async function createNewDraft(
  org: string,
  name: string,
  description: string,
  signal?: AbortSignal,
): Promise<ForkDraftResult> {
  const wire = draftDetailWireSchema.parse(
    await authoringJson(`/drafts`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ org, name, description }),
      signal,
    }),
  );
  return {
    draftId: wire.draft_id,
    revisionId: wire.current.revision_id,
    org: wire.org,
    name: wire.name,
  };
}

type GateWire = z.infer<typeof gateWireSchema>;

/**
 * The server's `GateError` taxonomy, rendered for a human.
 *
 * The wire field is a bare string on purpose — a stale enum mirror crashed the
 * whole task page the first time the server said something new (see
 * `gateWireSchema`). So an unknown code is shown verbatim rather than dropped:
 * a code nobody has labelled yet is still the truest thing we know about why
 * the rung could not answer.
 */
/* Mirrors ge_core GateError's nine members exactly (PR 102: two invented
   codes drifted in); unknown codes render verbatim by design. */
const GATE_ERROR_LABELS: Record<string, string> = {
  reward_file_missing: "the trial wrote no reward file",
  image_unresolvable: "the task image could not be resolved or pulled",
  verifier_failed: "the verifier crashed rather than scoring",
  artifact_missing: "an expected artifact handoff was absent",
  judge_unavailable: "the rubric's judge could not be reached",
  timeout: "the trial ran out of wall clock",
  container_crashed: "the container died mid-trial",
  credentials_failed: "credentials failed at run time",
  harness_error: "the harness failed before a trial could answer",
};

export function gateErrorLabel(code: string | null): string | undefined {
  if (!code) return undefined;
  return GATE_ERROR_LABELS[code] ?? code;
}

/**
 * One rung's own state, read off its own columns.
 *
 * NULL reward with NULL exceptions is the rung nobody has run — distinct from
 * a rung that ran and scored, and distinct again from one that threw. Those
 * three were collapsed into "pending unless the whole gate finished", which is
 * why a task whose nop had never run and a task mid-ladder looked identical.
 */
function rungCheck(
  id: "nop" | "oracle",
  label: string,
  gate: GateWire | null,
  reward: number | null | undefined,
  exceptions: number | null | undefined,
  target: number,
  running: boolean,
): GateCheck {
  const recorded = recordedRungCheck(id, label, gate);
  if (recorded) {
    if (recorded.status === "void") {
      return {
        ...recorded,
        detail:
          gateErrorLabel(gate?.gate_error ?? null) ??
          "the rung produced no trustworthy score",
      };
    }
    if (recorded.status === "fail" && reward !== null && reward !== undefined) {
      return { ...recorded, detail: `scored ${reward}` };
    }
    return recorded;
  }
  if (!gate || (reward === null && exceptions === null)) {
    return {
      id,
      label,
      kind: "check",
      status: running ? "running" : "not_run",
      offerable: !running,
      ...(gate?.gate_error && !running
        ? { detail: gateErrorLabel(gate.gate_error) }
        : {}),
    };
  }
  if ((exceptions ?? 0) > 0 || reward === null) {
    return {
      id,
      label,
      kind: "check",
      status: "void",
      detail:
        gateErrorLabel(gate.gate_error) ??
        "the rung produced no trustworthy score",
    };
  }
  return {
    id,
    label,
    kind: "check",
    status: reward === target ? "pass" : "fail",
    ...(reward === target ? {} : { detail: `scored ${reward}` }),
  };
}

function recordedRungCheck(
  id: "nop" | "oracle" | "check",
  label: string,
  gate: GateWire | null,
): GateCheck | null {
  const recorded = gate?.rungs.find((rung) => rung.rung === id);
  if (!recorded) return null;
  const ladderActive = gate?.rungs.some(
    (rung) => rung.status === "pending" || rung.status === "running",
  );
  const lane = executionLane(recorded.environment, recorded.region);
  return {
    id,
    label,
    kind: "check",
    status: recorded.status === "pending" ? "running" : recorded.status,
    // The check rung is chained by the worker after oracle; it has no
    // independent launch endpoint. Offering it here made "Run check" restart
    // the whole ladder while implying a narrower action.
    offerable:
      id !== "check" && recorded.status === "not_run" && !ladderActive,
    ...(recorded.trial_id ? { trialId: recorded.trial_id } : {}),
    ...(recorded.job_id ? { jobId: recorded.job_id } : {}),
    ...(lane ? { executionLane: lane } : {}),
  };
}

function executionLane(
  environment: string | null | undefined,
  region: string | null | undefined,
) {
  if (!environment) return undefined;
  const provider = environment === "gcpbatch"
    ? "GCP Batch"
    : environment === "docker"
      ? "Docker"
      : environment;
  return region ? `${provider} · ${region}` : provider;
}

/**
 * The gate as per-check facts (ticket 135).
 *
 * Five entries, one per thing we actually know, each with its own state:
 * schema and canary are ingest-time facts, nop and oracle are the two run
 * rungs, and check is Harbor's `analyze` phase (a). Canary is `kind: "info"`
 * — contamination provenance rather than a check anyone passes, since imports
 * legitimately lack ours (principal, 2026-08-26).
 */
export function gateChecks(gate: GateWire | null): GateCheck[] {
  const nopClean = gate?.nop_reward === 0 && (gate.nop_exceptions ?? 0) === 0;
  const oracleClean =
    gate?.oracle_reward === 1 && (gate.oracle_exceptions ?? 0) === 0;
  // A ladder mid-climb: the rung below answered cleanly and the verdict is
  // still open, so the rung above is running rather than absent.
  const climbing = !!gate && gate.checked_at === null && gate.gate_error === null;

  return [
    {
      id: "schema",
      label: gate?.schema_valid ? "schema valid" : "schema",
      kind: "check",
      status: !gate ? "not_run" : gate.schema_valid ? "pass" : "fail",
      ...(gate && !gate.schema_valid
        ? { detail: "the bundle does not match Harbor's task schema" }
        : {}),
    },
    {
      id: "canary",
      label: gate?.canary_present ? "canary present" : "canary absent",
      kind: "info",
      status: gate?.canary_present ? "pass" : "not_run",
      detail:
        "Contamination provenance, not a pass/fail check — imported bundles" +
        " legitimately carry no canary of ours.",
    },
    rungCheck(
      "nop",
      "nop 0.0",
      gate,
      gate?.nop_reward,
      gate?.nop_exceptions,
      0,
      // The wire can't tell nop-running from never-asked (both null);
      // rung-level status is the 135 follow-up. (Devin PR 102: declined.)
      false,
    ),
    rungCheck(
      "oracle",
      "oracle 1.0",
      gate,
      gate?.oracle_reward,
      gate?.oracle_exceptions,
      1,
      climbing && nopClean,
    ),
    checkRung(gate, nopClean, oracleClean, climbing),
  ];
}

/**
 * Harbor's `analyze` phase (a): an agent checks the bundle against the pinned
 * rubric, and reward 1.0 means a valid check was produced.
 *
 * The wire carries `quality_check_passed`, not "did it run" — the gate row has
 * no column for the latter. So a finished ladder with the boolean false is
 * rendered the way the server itself reads it (`outcome: checks_failed`)
 * rather than as a guess about which of the two it was; the detail says
 * exactly what is known.
 */
function checkRung(
  gate: GateWire | null,
  nopClean: boolean,
  oracleClean: boolean,
  climbing: boolean,
): GateCheck {
  const label = "check · harbor analyze";
  const recorded = recordedRungCheck("check", label, gate);
  if (recorded) {
    const report = gate?.quality_report;
    return {
      ...recorded,
      ...(report && report.trial_id === recorded.trialId
        ? {
            report: {
              agent: report.agent,
              model: report.model,
              criteria: report.criteria,
            },
          }
        : {}),
    };
  }
  if (!gate) return { id: "check", label, kind: "check", status: "not_run" };
  if (gate.quality_check_passed) {
    return { id: "check", label, kind: "check", status: "pass" };
  }
  if (!(nopClean && oracleClean)) {
    return {
      id: "check",
      label,
      kind: "check",
      status: "not_run",
      detail: "Runs once nop and oracle have both answered cleanly.",
    };
  }
  if (climbing) {
    return { id: "check", label, kind: "check", status: "running" };
  }
  return {
    id: "check",
    label,
    kind: "check",
    status: "fail",
    detail: "No passing check is recorded for this gate.",
  };
}

export function mapCriteria(
  wire:
    | z.infer<typeof criteriaWireSchema>
    | Omit<z.infer<typeof criteriaWireSchema>, "revision_id">,
): CriteriaSet {
  return {
    aggregation: wire.aggregation,
    ...(wire.rubric_documents.length ? { rubricDocuments: wire.rubric_documents } : {}),
    criteria: wire.criteria.map((criterion) => ({
      id: criterion.id,
      statement: criterion.statement,
      kind: criterion.kind,
      weight: criterion.weight,
      path: criterion.path,
      dimension: criterion.dimension,
      fn: criterion.function,
      config: criterion.config,
      ...(criterion.rubric ? { rubric: criterion.rubric } : {}),
      shared: criterion.shared,
      editable: criterion.editable,
    })),
  };
}

export async function loadAuthoringWorkspace(
  taskId: string,
): Promise<AuthoringWorkspace> {
  const task = taskWireSchema.parse(
    await authoringJson(`/tasks/${taskId}`),
  );
  const draft = draftWireSchema.parse(
    await authoringJson(`/tasks/${taskId}/drafts`, { method: "POST" }),
  );
  const [file, criteria, draftGate] = await Promise.all([
    authoringJson(`/drafts/${draft.draft_id}/files/instruction.md`).then(
      (payload) => fileWireSchema.parse(payload),
    ),
    authoringJson(`/drafts/${draft.draft_id}/criteria`).then((payload) =>
      criteriaWireSchema.parse(payload),
    ),
    authoringJson(
      `/drafts/${draft.draft_id}/revisions/${draft.current.revision_id}/gate`,
    ).then((payload) => draftGateWireSchema.parse(payload)),
  ]);
  const revisionId = draft.current.revision_id;
  if (
    file.revision_id !== revisionId ||
    criteria.revision_id !== revisionId ||
    draftGate.revision_id !== revisionId ||
    (draftGate.validity_gate &&
      draftGate.validity_gate.revision_id !== revisionId)
  ) {
    throw new Error("Authoring workspace changed while it was loading; reload it.");
  }

  return {
    draftId: draft.draft_id,
    revisionId,
    task: {
      id: task.task_id,
      evaluationMode: task.evaluation_mode,
      org: task.org,
      name: task.name,
      version: String(task.version),
      digest: draft.current.harbor_digest,
      title: task.title,
      instruction: file.content,
      domain: task.domain,
      harborVersion: task.task_format_version ?? task.profile_version ?? "unknown",
      contributorId: task.contributor_id,
      canRun: task.can_run,
      updatedAt: task.created_at,
      apps: task.app_slugs.map((slug) => ({ id: slug, name: slug })),
      gate: gateChecks(draftGate.validity_gate),
      gateOutcome: draftGate.validity_gate?.outcome ?? null,
      gatePassed: draftGate.validity_gate?.passed ?? false,
      authorRunStatus: task.author_run_status,
      state: task.state,
      provenance: task.provenance,
    },
    criteria: mapCriteria(criteria),
  };
}

/** The rung rewards and canary a gate row recorded, or null without one. */
function gateEvidence(gate: z.infer<typeof gateWireSchema> | null | undefined): TaskGateEvidence | null {
  return gate
    ? { nopReward: gate.nop_reward, oracleReward: gate.oracle_reward, canaryPresent: gate.canary_present }
    : null;
}

/**
 * The read-only live workspace for one immutable task — everything the run
 * surface needs from a single GET, no draft created and none required.
 * Imported benchmark tasks refuse draft creation (correctly), which is why
 * the run page must never load through the authoring path.
 */
export async function loadTaskPreviewWorkspace(
  taskId: string,
): Promise<{ task: Task; criteria: CriteriaSet }> {
  const wire = z
    .object({
      task: taskWireSchema,
      validity_gate: gateWireSchema.nullable(),
      instruction: z.string(),
      criteria: taskCriteriaWireSchema,
      can_edit: z.boolean(),
      can_save_private: z.boolean().optional(),
      can_run: z.boolean().optional(),
      continue_until_budget: z.boolean().nullable().default(null),
      task_toml: z.string(),
      config: z.record(z.string(), jsonValue).nullable().default(null),
      verifier_modes: verifierModesWireSchema.nullable().default(null),
    })
    .parse(await authoringJson(`/tasks/${taskId}/workspace`));
  const task = wire.task;
  return {
    task: {
      id: task.task_id,
      evaluationMode: task.evaluation_mode,
      org: task.org,
      name: task.name,
      version: String(task.version),
      digest: task.digest,
      archiveDigest: task.archive_digest ?? null,
      title: task.title,
      instruction: wire.instruction,
      domain: task.domain,
      category: task.category,
      tags: task.tags,
      harborVersion: task.task_format_version ?? task.profile_version ?? "unknown",
      contributorId: task.contributor_id,
      updatedAt: task.created_at,
      apps: task.app_slugs.map((slug) => ({ id: slug, name: slug })),
      gate: gateChecks(wire.validity_gate ?? task.validity_gate),
      gateOutcome: (wire.validity_gate ?? task.validity_gate)?.outcome ?? null,
      gatePassed: (wire.validity_gate ?? task.validity_gate)?.passed ?? false,
      gateEvidence: gateEvidence(wire.validity_gate ?? task.validity_gate),
      authorRunStatus: task.author_run_status,
      state: task.state,
      provenance: task.provenance,
      visibility: task.visibility,
      canEdit: wire.can_edit,
      canSavePrivate: wire.can_save_private,
      canRun: wire.can_run,
      continueUntilBudget: wire.continue_until_budget,
      taskToml: wire.task_toml,
      config: wire.config,
      verifierModes: wire.verifier_modes,
    },
    criteria: mapCriteria({
      ...wire.criteria,
      revision_id: "00000000-0000-0000-0000-000000000000",
    }),
  };
}

export async function writeAuthoringInstruction(
  workspace: AuthoringWorkspace,
  instruction: string,
): Promise<AuthoringWorkspace> {
  const draft = draftWireSchema.parse(
    await authoringJson(
      `/drafts/${workspace.draftId}/files/instruction.md`,
      {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          expected_revision_id: workspace.revisionId,
          content: instruction,
        }),
      },
    ),
  );
  const [criteria, draftGate] = await Promise.all([
    authoringJson(`/drafts/${workspace.draftId}/criteria`).then(
      (payload) => criteriaWireSchema.parse(payload),
    ),
    readRevisionGate(workspace.draftId, draft.current.revision_id),
  ]);
  if (
    criteria.revision_id !== draft.current.revision_id ||
    draftGate.revision_id !== draft.current.revision_id
  ) {
    throw new Error("Authoring workspace changed while it was loading; reload it.");
  }
  return {
    ...workspace,
    revisionId: draft.current.revision_id,
    task: {
      ...workspace.task,
      digest: draft.current.harbor_digest,
      instruction,
      gate: gateChecks(draftGate.validity_gate),
      gateOutcome: draftGate.validity_gate?.outcome ?? null,
      gatePassed: draftGate.validity_gate?.passed ?? false,
    },
    criteria: mapCriteria(criteria),
  };
}

export interface CriterionChanges {
  readonly statement?: string;
  readonly weight?: number;
}

export async function updateAuthoringCriterion(
  workspace: AuthoringWorkspace,
  criterionId: string,
  changes: CriterionChanges,
): Promise<AuthoringWorkspace> {
  const criteria = criteriaWireSchema.parse(
    await authoringJson(
      `/drafts/${workspace.draftId}/criteria/${encodeURIComponent(criterionId)}`,
      {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          expected_revision_id: workspace.revisionId,
          ...changes,
        }),
      },
    ),
  );
  const [file, draftGate] = await Promise.all([
    authoringJson(
      `/drafts/${workspace.draftId}/files/instruction.md`,
    ).then((payload) => fileWireSchema.parse(payload)),
    readRevisionGate(workspace.draftId, criteria.revision_id),
  ]);
  if (
    file.revision_id !== criteria.revision_id ||
    draftGate.revision_id !== criteria.revision_id
  ) {
    throw new Error("Authoring workspace changed while it was loading; reload it.");
  }
  return {
    ...workspace,
    revisionId: criteria.revision_id,
    task: {
      ...workspace.task,
      digest: draftGate.harbor_digest,
      instruction: file.content,
      gate: gateChecks(draftGate.validity_gate),
      gateOutcome: draftGate.validity_gate?.outcome ?? null,
      gatePassed: draftGate.validity_gate?.passed ?? false,
    },
    criteria: mapCriteria(criteria),
  };
}

export async function removeAuthoringCriterion(
  workspace: AuthoringWorkspace,
  criterionId: string,
): Promise<AuthoringWorkspace> {
  const query = new URLSearchParams({
    expected_revision_id: workspace.revisionId,
  });
  const criteria = criteriaWireSchema.parse(
    await authoringJson(
      `/drafts/${workspace.draftId}/criteria/${encodeURIComponent(criterionId)}?${query}`,
      { method: "DELETE" },
    ),
  );
  const [file, draftGate] = await Promise.all([
    authoringJson(
      `/drafts/${workspace.draftId}/files/instruction.md`,
    ).then((payload) => fileWireSchema.parse(payload)),
    readRevisionGate(workspace.draftId, criteria.revision_id),
  ]);
  if (
    file.revision_id !== criteria.revision_id ||
    draftGate.revision_id !== criteria.revision_id
  ) {
    throw new Error("Authoring workspace changed while it was loading; reload it.");
  }
  return {
    ...workspace,
    revisionId: criteria.revision_id,
    task: {
      ...workspace.task,
      digest: draftGate.harbor_digest,
      instruction: file.content,
      gate: gateChecks(draftGate.validity_gate),
      gateOutcome: draftGate.validity_gate?.outcome ?? null,
      gatePassed: draftGate.validity_gate?.passed ?? false,
    },
    criteria: mapCriteria(criteria),
  };
}

function readRevisionGate(
  draftId: string,
  revisionId: string,
) {
  return authoringJson(
    `/drafts/${draftId}/revisions/${revisionId}/gate`,
  ).then((payload) => draftGateWireSchema.parse(payload));
}

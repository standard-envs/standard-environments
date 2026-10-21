import { z } from "zod";

import { githubCallbackQuery } from "@/lib/github-callback";
import { API_BASE_URL } from "@/lib/api-base";

import { requestErrorDetail } from "./client";
import { CustomBenchmarkRequestError, fetchCustomBenchmarkJson } from "./custom-benchmarks-client";

const fileWireSchema = z.object({
  path: z.string(),
  size: z.number().int().nonnegative(),
  edited: z.boolean(),
  changed_upstream: z.boolean(),
  digest: z.string().nullable(),
  instruction_recovery: z.boolean().default(false),
});

const instructionRecoveryWireSchema = fileWireSchema.extend({
  folder: z.string(),
  task_id: z.string().uuid(),
  draft_id: z.string().uuid(),
  revision_id: z.string().uuid(),
});

const pullLinkWireSchema = z.object({ number: z.number().int(), url: z.string(), branch: z.string() });

const listingWireSchema = z.object({
  picked: z.boolean(),
  pull_request: pullLinkWireSchema.nullable(),
  benchmark_id: z.string().uuid(),
  source_id: z.string().uuid(),
  full_name: z.string(),
  commit: z.string(),
  rebase_conflict: z.object({
    message: z.string(),
    import_id: z.string().uuid().nullable(),
    instructions: z.array(instructionRecoveryWireSchema),
  }).nullish(),
  skills: z.array(
    z.object({ folder: z.string(), path: z.string(), files: z.array(fileWireSchema) }),
  ),
  files: z.array(fileWireSchema),
  roots: z.object({ skills: z.array(z.string()), files: z.array(z.string()) }),
  unlisted: z.array(fileWireSchema),
  tasks: z.array(
    z.object({
      task_id: z.string().uuid(),
      name: z.string(),
      folder: z.string(),
      path: z.string(),
      instruction_paths: z.array(z.string()).optional(),
      edited: z.boolean(),
      instruction_edited: z.boolean().default(false),
      draft_id: z.string().uuid().nullable(),
      revision_id: z.string().uuid().nullable(),
      other_changes: z.array(z.string()),
    }),
  ),
  view: z.object({
    open_paths: z.array(z.string()),
    selected_task_ids: z.array(z.string().uuid()),
    saved: z.boolean(),
  }),
});

const outcomeWireSchema = z.object({
  task_id: z.string().uuid(),
  path: z.string(),
  edited: z.boolean(),
  reason: z.string().nullable(),
  draft_id: z.string().uuid().nullable(),
});

const overlaysWireSchema = z.object({
  committed_overlay_id: z.string().uuid().nullable(),
  edited_overlay_id: z.string().uuid().nullable(),
});

/** One prompt file of the repository, marked when the workspace holds an edit of it. */
export interface PromptFile {
  readonly path: string;
  readonly size: number;
  readonly edited: boolean;
  /** Edited from content the imported commit no longer has. */
  readonly changedUpstream: boolean;
  /** The edit's content digest; null when unedited. */
  readonly digest: string | null;
  /** Server permission to edit an unlisted instruction; absent cached values deny recovery. */
  readonly instructionRecovery?: boolean;
}

/** One imported task's instruction, and the draft that holds its edit. */
export interface PromptTask {
  readonly taskId: string;
  readonly name: string;
  readonly folder: string;
  readonly path: string;
  /** Executable root and single-step instruction files in the imported bundle. */
  readonly instructionPaths: readonly string[];
  readonly edited: boolean;
  /** This revision changes an executable instruction declared by the task. */
  readonly instructionEdited: boolean;
  readonly draftId: string | null;
  /** The draft's current revision, which a launch names to run it. */
  readonly revisionId: string | null;
  /** Files besides the instruction that the draft changes, such as its grader. */
  readonly otherChanges: readonly string[];
}

/** Whether a task declares its root instruction as an executable path. */
export function hasDeclaredRootInstruction(task: PromptTask): boolean {
  return task.instructionPaths.includes(task.path);
}

/** Exact retained draft identity required by recovery file reads and writes. */
export interface PromptRecoveryVersion {
  readonly draftId: string;
  readonly revisionId: string;
}

/** Headers that keep retained old drafts from falling through to current task files. */
function recoveryHeaders(recovery?: PromptRecoveryVersion): Record<string, string> {
  return recovery ? { "X-Prompt-Draft-Id": recovery.draftId, "X-Prompt-Revision-Id": recovery.revisionId } : {};
}

/** An instruction edit retained on its old task draft after repository reimport. */
export interface PromptInstructionRecovery extends PromptFile {
  readonly folder: string;
  readonly taskId: string;
  readonly draftId: string;
  readonly revisionId: string;
}

/** Retained instruction edits that must be recovered before normal workspace operations. */
export interface PromptRebaseConflict {
  readonly message: string;
  readonly importId: string | null;
  readonly instructions: readonly PromptInstructionRecovery[];
}

/** What a benchmark's repository declares as prompts at the imported commit. */
export interface PromptListing {
  /** The owner picked these prompts; otherwise the repository's ge.toml names them. */
  readonly picked: boolean;
  /** The pull request the workspace opened, as last pushed. */
  readonly pullRequest: PromptPullRequestLink | null;
  readonly fullName: string;
  readonly commit: string;
  readonly rebaseConflict?: PromptRebaseConflict | null;
  readonly skills: readonly {
    readonly folder: string;
    readonly path: string;
    readonly files: readonly PromptFile[];
  }[];
  readonly files: readonly PromptFile[];
  /** The skills roots and file paths or globs applied, unexpanded, for the picker to re-save. */
  readonly roots: { readonly skills: readonly string[]; readonly files: readonly string[] };
  /** Edits of files the listing no longer shows (gone upstream or unpicked); they still reach a pull. */
  readonly unlisted: readonly PromptFile[];
  readonly tasks: readonly PromptTask[];
  /** The caller's ticks from their last visit, wherever it was. */
  readonly view: PromptView & { readonly saved: boolean };
}

/** One user's ticks on a benchmark's prompts: files open to edit, tasks picked for a bulk edit. */
export interface PromptView {
  readonly openPaths: readonly string[];
  readonly selectedTaskIds: readonly string[];
}

/** The pull request a workspace opened on its repository. */
export interface PromptPullRequestLink {
  readonly number: number;
  readonly url: string;
  readonly branch: string;
}

/** What a push made: the pull request, its new commit and the paths it wrote. */
export interface PromptPullRequest extends PromptPullRequestLink {
  readonly commit: string;
  readonly files: readonly string[];
}

/** What a bulk edit did to one task: edited, or left alone with the reason. */
export interface InstructionOutcome {
  readonly taskId: string;
  readonly path: string;
  readonly edited: boolean;
  readonly reason: string | null;
  readonly draftId: string | null;
}

/** One edit applied to many tasks' instructions. */
export type InstructionsEdit =
  | { readonly op: "append"; readonly taskIds: readonly string[]; readonly text: string }
  | {
      readonly op: "replace";
      readonly taskIds: readonly string[];
      readonly old: string;
      readonly new: string;
    };

/** The overlay ids of the Committed prompts and Edited prompts arms; null with no skills. */
export interface PromptOverlays {
  readonly committedOverlayId: string | null;
  readonly editedOverlayId: string | null;
}

/** A listing file from its wire shape. */
function fileFromWire(wire: z.infer<typeof fileWireSchema>): PromptFile {
  return {
    path: wire.path,
    size: wire.size,
    edited: wire.edited,
    changedUpstream: wire.changed_upstream,
    digest: wire.digest,
    instructionRecovery: wire.instruction_recovery,
  };
}

/** The benchmark's prompt workspace route prefix. */
const prompts = (benchmarkId: string) => `/custom-benchmarks/${benchmarkId}/prompts`;

/** A repository path with each folder name encoded, so the route reads it whole. */
function filePath(benchmarkId: string, path: string): string {
  return `${prompts(benchmarkId)}/files/${path.split("/").map(encodeURIComponent).join("/")}`;
}

/** The benchmark's declared prompts, each marked when the workspace edited it. */
export async function fetchPromptListing(
  benchmarkId: string,
  signal?: AbortSignal,
): Promise<PromptListing> {
  const wire = listingWireSchema.parse(
    await fetchCustomBenchmarkJson(prompts(benchmarkId), { signal }),
  );
  return {
    picked: wire.picked,
    pullRequest: wire.pull_request,
    fullName: wire.full_name,
    commit: wire.commit,
    rebaseConflict: wire.rebase_conflict ? {
      message: wire.rebase_conflict.message,
      importId: wire.rebase_conflict.import_id,
      instructions: wire.rebase_conflict.instructions.map((file) => ({
        ...fileFromWire(file), folder: file.folder, taskId: file.task_id,
        draftId: file.draft_id, revisionId: file.revision_id,
      })),
    } : null,
    skills: wire.skills.map((skill) => ({
      folder: skill.folder,
      path: skill.path,
      files: skill.files.map(fileFromWire),
    })),
    files: wire.files.map(fileFromWire),
    roots: wire.roots,
    unlisted: wire.unlisted.map(fileFromWire),
    tasks: wire.tasks.map((task) => ({
      taskId: task.task_id,
      name: task.name,
      folder: task.folder,
      path: task.path,
      instructionPaths: task.instruction_paths ?? [task.path],
      edited: task.edited,
      instructionEdited: task.instruction_edited,
      draftId: task.draft_id,
      revisionId: task.revision_id,
      otherChanges: task.other_changes,
    })),
    view: {
      openPaths: wire.view.open_paths,
      selectedTaskIds: wire.view.selected_task_ids,
      saved: wire.view.saved,
    },
  };
}

/** One file as the workspace has it: its edit, or the committed text. */
export function fetchPromptFile(
  benchmarkId: string,
  path: string,
  signal?: AbortSignal,
  recovery?: PromptRecoveryVersion,
): Promise<string> {
  return queuePromptFileRead(() => readPromptFile(benchmarkId, path, signal, recovery), signal);
}

let pendingFileRead: Promise<unknown> = Promise.resolve();

/** Queue explicit file opens across benchmarks, removing canceled readers before fetch. */
function queuePromptFileRead<T>(read: () => Promise<T>, signal?: AbortSignal): Promise<T> {
  const pending = pendingFileRead.then(() => {
    signal?.throwIfAborted();
    return read();
  });
  pendingFileRead = pending.catch(() => undefined);
  if (!signal) return pending;
  let cancel: () => void;
  const canceled = new Promise<never>((_resolve, reject) => {
    cancel = () => reject(signal.reason);
    if (signal.aborted) cancel();
    else signal.addEventListener("abort", cancel, { once: true });
  });
  return Promise.race([pending, canceled]).finally(() => signal.removeEventListener("abort", cancel));
}

/** The API's retry delay when another tab or caller occupies prompt admission. */
export class PromptFileAdmissionError extends CustomBenchmarkRequestError {
  readonly retryAfterMs: number;

  /** Retain the server delay for the existing query retry policy. */
  constructor(message: string, retryAfter: string | null) {
    super(message, 429);
    const seconds = retryAfter === null ? NaN : Number(retryAfter);
    const delay = Number.isFinite(seconds) ? seconds * 1_000 : Date.parse(retryAfter ?? "") - Date.now();
    this.retryAfterMs = Number.isFinite(delay) ? Math.max(0, delay) : 30_000;
  }
}

/** Consume the response before releasing this tab's file reader. */
async function readPromptFile(
  benchmarkId: string,
  path: string,
  signal?: AbortSignal,
  recovery?: PromptRecoveryVersion,
): Promise<string> {
  const response = await fetch(`${API_BASE_URL}${filePath(benchmarkId, path)}`, { signal, ...(recovery ? { headers: recoveryHeaders(recovery) } : {}) });
  if (!response.ok) {
    const payload: unknown = await response.json().catch(() => null);
    if (response.status === 429) throw new PromptFileAdmissionError(
      requestErrorDetail(payload, response.status, "Custom benchmark"), response.headers.get("Retry-After"),
    );
    throw new CustomBenchmarkRequestError(
      requestErrorDetail(payload, response.status, "Custom benchmark"),
      response.status,
    );
  }
  try {
    // Strict, so a binary file is refused rather than saved back with replacement characters.
    return new TextDecoder("utf-8", { fatal: true }).decode(await response.arrayBuffer());
  } catch (error) {
    if (!(error instanceof TypeError)) throw error;
    throw new PromptFileNotText(path);
  }
}

/** A prompt file whose bytes are not UTF-8, so the text editor must not open it. */
export class PromptFileNotText extends Error {
  constructor(readonly path: string) {
    super(`${path} is not UTF-8 text, so it is not edited here.`);
    this.name = "PromptFileNotText";
  }
}

/** Saves *text* as the workspace's content of *path*. */
export async function savePromptFile(
  benchmarkId: string,
  path: string,
  text: string,
  recovery?: PromptRecoveryVersion,
): Promise<PromptRecoveryVersion | null> {
  const result = z.object({ draft_id: z.string().uuid().nullish(), revision_id: z.string().uuid().nullish() }).parse(
    await fetchCustomBenchmarkJson(filePath(benchmarkId, path), {
      method: "PUT", body: text, headers: { "content-type": "text/plain", ...recoveryHeaders(recovery) },
    }),
  );
  if (result.draft_id && result.revision_id) return { draftId: result.draft_id, revisionId: result.revision_id };
  if (recovery) throw new Error("The saved instruction version is unavailable. Reload its recovery listing before saving again.");
  return null;
}

/** DELETEs *path*, throwing the server's refusal; the routes answer 204 with no body. */
async function deleteAt(path: string, recovery?: PromptRecoveryVersion): Promise<void> {
  const response = await fetch(`${API_BASE_URL}${path}`, { method: "DELETE", ...(recovery ? { headers: recoveryHeaders(recovery) } : {}) });
  if (!response.ok) {
    const payload: unknown = await response.json().catch(() => null);
    throw new CustomBenchmarkRequestError(
      requestErrorDetail(payload, response.status, "Custom benchmark"),
      response.status,
    );
  }
}

/** Discards the workspace's edit of *path*, back to the committed text. */
export async function discardPromptFile(benchmarkId: string, path: string, recovery?: PromptRecoveryVersion): Promise<void> {
  await deleteAt(filePath(benchmarkId, path), recovery);
}

/** Applies one edit to each selected task's instruction, all or none. */
export async function editInstructions(
  benchmarkId: string,
  edit: InstructionsEdit,
): Promise<readonly InstructionOutcome[]> {
  const body =
    edit.op === "append"
      ? { op: "append", task_ids: edit.taskIds, text: edit.text }
      : { op: "replace", task_ids: edit.taskIds, old: edit.old, new: edit.new };
  const wire = z.object({ items: z.array(outcomeWireSchema) }).parse(
    await fetchCustomBenchmarkJson(`${prompts(benchmarkId)}/instructions`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  );
  return wire.items.map((item) => ({
    taskId: item.task_id,
    path: item.path,
    edited: item.edited,
    reason: item.reason,
    draftId: item.draft_id,
  }));
}

/** Builds the overlays both arms of a comparison run. */
export async function buildPromptOverlays(benchmarkId: string): Promise<PromptOverlays> {
  const wire = overlaysWireSchema.parse(
    await fetchCustomBenchmarkJson(`${prompts(benchmarkId)}/overlays`, { method: "POST" }),
  );
  return {
    committedOverlayId: wire.committed_overlay_id,
    editedOverlayId: wire.edited_overlay_id,
  };
}

const treeWireSchema = z.object({
  commit: z.string(),
  entries: z.array(
    z.object({
      path: z.string(),
      kind: z.enum(["folder", "file"]),
      size: z.number().int().nonnegative(),
    }),
  ),
});

/** The repository's folders and files at the imported commit, to pick prompts from. */
export interface PromptTree {
  readonly commit: string;
  readonly entries: readonly {
    readonly path: string;
    readonly kind: "folder" | "file";
    readonly size: number;
  }[];
}

/** The prompts a benchmark edits: skill folders (or folders of them) and files. */
export interface PromptPicks {
  readonly skills: readonly string[];
  readonly files: readonly string[];
}

/** The repository tree at the benchmark's imported commit. */
export async function fetchPromptTree(
  benchmarkId: string,
  signal?: AbortSignal,
): Promise<PromptTree> {
  return treeWireSchema.parse(
    await fetchCustomBenchmarkJson(`${prompts(benchmarkId)}/tree`, { signal }),
  );
}

/** Stores the picked prompts in place of the repository's ge.toml. */
export async function savePromptPicks(benchmarkId: string, picks: PromptPicks): Promise<void> {
  await fetchCustomBenchmarkJson(`${prompts(benchmarkId)}/picks`, {
    method: "PUT",
    body: JSON.stringify(picks),
  });
}

/** Remembers the caller's ticks on this benchmark, replacing the last saved set. */
export async function savePromptView(benchmarkId: string, view: PromptView): Promise<void> {
  await fetchCustomBenchmarkJson(`${prompts(benchmarkId)}/view`, {
    method: "PUT",
    body: JSON.stringify({ open_paths: view.openPaths, selected_task_ids: view.selectedTaskIds }),
  });
}

/** Forgets the picked prompts, so the repository's ge.toml names them again. */
export async function clearPromptPicks(benchmarkId: string): Promise<void> {
  await deleteAt(`${prompts(benchmarkId)}/picks`);
}

/** GitHub's sign-in URL for opening or updating the benchmark's pull request. */
export async function startPullRequest(benchmarkId: string): Promise<string> {
  const wire = z
    .object({ authorize_url: z.string() })
    .parse(
      await fetchCustomBenchmarkJson(`${prompts(benchmarkId)}/pull-request/start?${githubCallbackQuery()}`, {
        method: "POST",
      }),
    );
  return wire.authorize_url;
}

/** Hands GitHub's code to the API, which pushes the edits and revokes the token. */
export async function pushPullRequest(
  benchmarkId: string,
  signIn: { readonly code: string; readonly state: string },
): Promise<PromptPullRequest> {
  return pullLinkWireSchema
    .extend({ commit: z.string(), files: z.array(z.string()) })
    .parse(
      await fetchCustomBenchmarkJson(`${prompts(benchmarkId)}/pull-request`, {
        method: "POST",
        body: JSON.stringify(signIn),
      }),
    );
}

import { API_BASE_URL } from "@/lib/api-base";
import { refusalDelay } from "@/lib/stream-backoff";
import { ApiRequestError, requestErrorDetail } from "./client";

export interface QaEvidenceFilter {
  comparison_id: string; model: string; harness: string; version: string; run_id: string;
  model_keys?: string[] | null;
  task_ids?: string[] | null;
}
export interface QaEvidenceGroups {
  max_selected_runs: number;
  groups: { id: string; name: string; unavailable: boolean; parts: { id: string; name: string }[] | null }[];
}
export interface QaEvidenceSelection {
  runs_only?: boolean;
  max_selected_runs: number;
  unavailable: boolean;
  models: { key: string; model: string; model_name: string | null; model_provider: string | null; reasoning_effort: string | null }[];
  parts: { id: string; name: string }[] | null;
  tasks: { task_id: string; task_org: string; task_name: string; task_version: number }[];
  harnesses: string[];
  versions: string[];
  runs: { run_id: string; created_at: string; index: number }[];
  selected_run: { run_id: string; created_at: string; index: number } | null;
  runs_total: number;
  runs_next_offset: number | null;
  run_count: number;
  task_count: number;
  job_count: number;
  trial_count: number;
  oversized: boolean;
  selection_digest: string | null;
  selection: { group_ids: string[]; selected_jobs: Record<string, string[]>; trial_ids: string[]; task_ids: string[] } | null;
}

/** Read group metadata without the benchmark's execution inventory. */
export function qaEvidenceGroups(benchmarkId: string, signal?: AbortSignal, request = qaRequest) {
  return request<QaEvidenceGroups>(`/benchmarks/${benchmarkId}/evidence-groups`, "GET", undefined, signal);
}

/** Preview one group and its filters, recovering facets when the selection is too large. */
export async function qaEvidenceSelection(benchmarkId: string, filter: QaEvidenceFilter, runOffset = 0, signal?: AbortSignal, request = qaRequest) {
  try {
    const data = await qaEvidenceSelectionPage(benchmarkId, filter, true, runOffset, signal, request);
    return { data, capacity: false };
  } catch (error) {
    if (!qaEvidenceCapacity(error)) throw error;
    const data = await qaEvidenceSelectionPage(benchmarkId, filter, false, runOffset, signal, request);
    return { data, capacity: true };
  }
}

/** Read one scoped preview page with or without its frozen identities. */
export function qaEvidenceSelectionPage(benchmarkId: string, filter: QaEvidenceFilter, includeSelection: boolean, runOffset: number, signal?: AbortSignal, request = qaRequest) {
  return request<QaEvidenceSelection>(`/benchmarks/${benchmarkId}/evidence-selection`, "POST", { filter, include_selection: includeSelection, run_offset: runOffset }, signal);
}

/** Identify a response that allows a facets-only recovery read. */
export function qaEvidenceCapacity(error: unknown) {
  return error instanceof ApiRequestError && error.status === 413;
}
export interface QaAnalyzeSelection {
  /** Which row source the ids belong to; absent on selections frozen before Model groups. */
  grouping?: "standard" | "models";
  /** The saved Standard group; Model groups has one setup per benchmark and none. */
  group_id: string | null;
  partition_id: string | null;
  revision: string;
  candidate_ids: string[];
  evidence_digest: string;
  analysis_ids: string[];
}
export interface QaContext {
  analyze_selection?: QaAnalyzeSelection | null;
  analyze_snapshot?: {
    group_name: string;
    rows: { id: string; model_group?: string; configuration: { model_name: string; model_provider: string; reasoning_effort: string | null; effective_reasoning_effort?: string | null; harness: string; harness_version: string | null }; run_ids: string[]; trial_ids: string[] }[];
  };
  selected_jobs?: Record<string, string[]> | null;
  trial_ids?: string[] | null;
  evidence_filter?: QaEvidenceFilter | null;
  task_ids: string[];
  group_ids: string[];
  job_ids: string[];
  analysis_ids: string[];
  /** Repository sessions: the Prompts ticks Task QA may edit. Collections: the picked files. */
  editable_paths: string[];
  /** Ticked files Task QA cannot edit, each with the reason; server-computed. */
  unavailable_prompts?: { path: string; reason: string }[];
  /** The issue this conversation sets out to fix; its refinements carry it onward. */
  issue_id?: string | null;
}

/** A conversation's start from one issue: its evidence and what to ask for. */
export interface QaIssueStart {
  context: QaContext;
  title: string;
  objective: string;
}

/** Send explicit request fields; server-owned snapshots never return as client provenance. */
export function qaContextRequest(context: QaContext): QaContext {
  return {
    task_ids: context.task_ids, group_ids: context.group_ids, job_ids: context.job_ids,
    analysis_ids: context.analysis_ids, editable_paths: context.editable_paths,
    selected_jobs: context.selected_jobs, trial_ids: context.trial_ids,
    evidence_filter: context.evidence_filter,
    ...(context.analyze_selection === undefined ? {} : { analyze_selection: context.analyze_selection }),
    ...(context.issue_id ? { issue_id: context.issue_id } : {}),
  };
}
export interface QaTurn {
  request_id?: string;
  turn_id: string;
  message: string;
  answer: string;
  error?: string | null;
  status: string;
  context_revision: number;
  context?: QaContext & { intent?: "question" | "refine" };
  usage: Record<string, unknown>;
  evidence: Record<string, unknown>[];
  feedback: "positive" | "negative" | null;
  /** Server time the turn was saved; absent on a turn still being sent. */
  created_at?: string;
}
export interface QaProposal {
  kind?: "prompt";
  proposal_id: string;
  /** The turn whose answer prepared these prompt edits. */
  turn_id?: string | null;
  rationale: string;
  status: string;
  changes: { path: string; diff: string; digest: string }[];
  result: { group_ids?: string[]; benchmark_id?: string };
}
/** How a build left one pick; `queued` until a call reaches it. */
export interface QaPickState {
  status: "added" | "refused" | "stale";
  fork_id?: string;
  detail?: string;
  successor?: string | null;
}
/** A list a builder chat showed: what the user answers, and how far its build got. */
export interface QaBenchmarkList {
  kind: "benchmark_picks";
  proposal_id: string;
  turn_id?: string | null;
  status: string;
  /** Members the user added on the page and chose to keep; the build leaves them in. */
  keep: { task_id: string; name: string }[];
  picks: { task_id: string; name: string; title: string; benchmark: string; reason: string; required_keys: string[] }[];
  benchmark: {
    name: string;
    description: string;
    domain_keys: string[];
    capability_keys: string[];
    environment_keys: string[];
    tags: string[];
  };
  build: { benchmark_id?: string; picks?: Record<string, QaPickState> };
}
export interface QaSession {
  /** The conversation plugin identifier returned by the API. */
  plugin?: string;
  prompt_selection_error?: string | null;
  /** True when prompt files come from the benchmark's Prompts tab ticks. */
  prompts_tab?: boolean;
  session_id: string;
  title: string;
  plugin_title?: string;
  /** False for a plugin that reads no evidence: no selection, refinement or prompt cards. */
  evidence?: boolean;
  /** Null once the benchmark this chat built is deleted. */
  built_benchmark_id?: string | null;
  context: QaContext;
  context_revision: number;
  status: string;
  model: string;
  error: string | null;
  turns: QaTurn[];
  proposals: (QaProposal | QaBenchmarkList)[];
  cursor: number;
  artifacts: { path: string; format: string; atif_status?: "converted" | "failed" | "unavailable" }[];
}
export interface QaExperiment {
  kind?: "skill_refinement";
  prompt_diffs: { path: string; diff: string }[];
  task_ids: string[];
  affected_task_ids: string[];
  task_drafts: Record<
    string,
    { draft_id: string; expected_revision_id: string }
  >;
  committed_overlay_id: string | null;
  edited_overlay_id: string | null;
  commit: string;
}

/** Same-origin authenticated requests; runtime capabilities never reach the browser. */
export async function qaRequest<T>(
  path: string,
  method = "GET",
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch(`${API_BASE_URL}/task-qa${path}`, {
    method,
    signal,
    headers: { "content-type": "application/json" },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok)
    throw new ApiRequestError(requestErrorDetail(payload, response.status, "Task QA"), response.status);
  return payload as T;
}

/** Subscribe from the retained cursor; EventSource replays after a lost connection. */
export function qaStream(
  sessionId: string,
  cursor: number,
  onEvent: (event: {
    sequence: number;
    kind: string;
    turn_id: string | null;
    payload: Record<string, unknown>;
  }) => void,
  onConnection: (connected: boolean) => void,
): () => void {
  let closed = false;
  let lastSequence = cursor;
  let retry: ReturnType<typeof setTimeout> | undefined;
  let refusals = 0;
  let stream: EventSource;
  /** Reopen an HTTP-closed connection from the last successfully applied event. */
  function connect() {
    if (closed) return;
    stream = new EventSource(
      `${API_BASE_URL}/task-qa/sessions/${sessionId}/stream?after=${lastSequence}`,
    );
    stream.onopen = () => {
      refusals = 0;
      onConnection(true);
    };
    stream.onerror = () => {
      onConnection(false);
      if (stream.readyState === EventSource.CLOSED && !closed) {
        stream.close();
        clearTimeout(retry);
        retry = setTimeout(connect, refusalDelay(refusals));
        refusals += 1;
      }
    };
    stream.addEventListener("unavailable", () => {
      closed = true;
      clearTimeout(retry);
      stream.close();
      onConnection(false);
      onEvent({
        sequence: lastSequence + 1,
        kind: "unavailable",
        turn_id: null,
        payload: {},
      });
    });
    stream.onmessage = (event) => {
      const value = JSON.parse(event.data);
      onEvent(value);
      lastSequence = Math.max(lastSequence, value.sequence);
    };
  }
  connect();
  return () => {
    closed = true;
    clearTimeout(retry);
    stream.close();
  };
}

/** Share the evidence inventory cache identity with saved-group editors. */
export function qaEvidenceChoicesKey(userId: string, benchmarkId: string) {
  return ["task-qa-evidence-choices", userId, benchmarkId] as const;
}

/** Whether the caller has a saved conversation with *plugin* in one workspace: a benchmark's, or the one outside any. */
export async function hasSavedConversations(signal: AbortSignal | undefined, plugin: string, benchmarkId?: string): Promise<boolean> {
  const params = new URLSearchParams({ plugin });
  if (benchmarkId) params.set("benchmark_id", benchmarkId);
  const page = await qaRequest<{ items: unknown[] }>(`/sessions?${params}`, "GET", undefined, signal);
  return page.items.length > 0;
}

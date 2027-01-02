import { UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import type {
  EddBoard, EddBoardSummary, EddBriefStage, EddScaffoldPreviewResponse, EddTemplate, EddValidationResult,
} from "@/data/edd-client";
import { ARTIFACT_ID_PATTERN } from "@/data/refinement-client";

/** Shared compact chrome classes for EDD form controls. */
export const EDD_LABEL = "font-mono text-[10.5px] uppercase tracking-[0.06em] text-faint";
export const EDD_DIALOG = "fixed inset-0 z-[100000] grid place-items-center bg-black/60 p-4";
export const EDD_MODAL = "surface-card grid max-h-[90vh] min-h-0 w-full max-w-4xl min-w-0 grid-cols-1 grid-rows-[auto_1fr] overflow-clip rounded-2xl";

/** Ordered sub-views inside Hub `/tasks?section=edd`. */
export const EDD_VIEWS = [
  { id: "board", label: "Board" },
  { id: "paths", label: "Paths & Probes" },
  { id: "seed", label: "Seed First" },
  { id: "agent", label: "Agent Loop & QA" },
] as const;

export type EddView = (typeof EDD_VIEWS)[number]["id"];
export const DEFAULT_EDD_VIEW: EddView = "board";

/** Resolve a `?view=` query parameter to a supported EDD view id. */
export function eddViewFrom(requested: string | null | undefined): EddView {
  return EDD_VIEWS.find(/** Match view id. */ (item) => item.id === requested)?.id ?? DEFAULT_EDD_VIEW;
}

/** Build a `/tasks?section=eval-planner` URL for a draft while keeping unrelated query parameters. */
export function evalPlannerUrl(search: string, planId: string): string {
  const params = new URLSearchParams(search);
  params.set("section", "eval-planner");
  params.delete("board");
  params.delete("view");
  params.set("plan", planId);
  params.set("view", "plan");
  return `/tasks?${params.toString()}`;
}

/** Build a `/tasks?section=edd` URL while keeping unrelated query parameters such as `docs`. */
export function eddUrl(search: string, boardId: string | null, view: EddView): string {
  const params = new URLSearchParams(search);
  params.set("section", "edd");
  if (boardId) params.set("board", boardId);
  else params.delete("board");
  if (view !== DEFAULT_EDD_VIEW) params.set("view", view);
  else params.delete("view");
  return `/tasks?${params.toString()}`;
}

/** Build a `/tasks?section=eval-library&view=artifacts` URL for one artifact section and optional ID. */
export function evalLibraryArtifactsUrl(artifactSection: "edd" | "state-packs", artifactId?: string): string {
  const params = new URLSearchParams({
    section: "eval-library",
    view: "artifacts",
    artifactSection,
    ...(artifactId ? { artifact: artifactId } : {}),
  });
  return `/tasks?${params.toString()}`;
}

/** Live-invalidated keys for board lists and stored board details only. */
export const eddKeys = {
  /** Everything a live event re-reads. */
  all: (userId: string) => ["edd", userId] as const,
  /** The list of boards. */
  boards: (userId: string) => ["edd", userId, "boards"] as const,
  /** One stored board. */
  board: (userId: string, boardId: string) => ["edd", userId, "board", boardId] as const,
};

/** Match repository writes for one board and viewer. */
export function eddRepoWriteFilter(userId: string, boardId: string | null) {
  return { mutationKey: ["edd-repos", userId, boardId], exact: true };
}

/** Separate static template cache key outside the live-invalidated boards prefix. */
export const eddTemplateKeys = { all: /** The service's templates. */ (userId: string) => ["edd-templates", userId] as const };

/** Separate preview keys outside `eddKeys.all` so live board events never wipe previews. */
export const eddPreviewKeys = {
  /** One stage's brief. */
  brief: (userId: string, boardId: string, stage: EddBriefStage) => ["edd-preview", userId, "brief", boardId, stage] as const,
  /** The validation at one port base. */
  validate: (userId: string, boardId: string, port: number | null) => ["edd-preview", userId, "validate", boardId, port] as const,
  /** The scaffold preview at one port base. */
  scaffold: (userId: string, boardId: string, port: number | null) => ["edd-preview", userId, "scaffold", boardId, port] as const,
};

export interface EddNodeRecord extends Record<string, unknown> {
  id: string; label: string; kind: string; runtime_mode?: string; description?: string;
  seed_strategy: string; seed_spec: string; db_source_hint: string; state_pack_id: string; recon_notes: string;
}
export interface EddEdgeRecord extends Record<string, unknown> {
  id: string; source: string; target: string; kind?: string; label?: string;
}
export interface EddPathRecord extends Record<string, unknown> {
  id: string; name: string; category: string; status: string; trigger: string;
  expected_behavior: string; failure_probes: string; involved_node_ids: string[]; origin?: string; user_edited?: boolean;
}
export interface EddIterationRecord extends Record<string, unknown> {
  id: string; version?: number; phase?: string; model_used?: string; created_at?: string;
  summary?: string; what_broke?: string; fix_plan?: string; path_results?: Record<string, string>;
  linked_eval_id?: string | null; linked_session_id?: string | null; linked_state_pack_id?: string | null;
}
export interface EddModelRoadmap {
  frontier_model: string; eval_refinement_goal: string; target_oss_model: string;
}
export interface EddArchitectureRecord {
  template_id: string; template_name: string; agent_pattern: string; framework: string;
  template_repo: string; delegated_harness: string; persistence_strategy: string; delegation_pattern: string;
  model_roadmap: EddModelRoadmap;
}
export interface EddGenerationSummary {
  repos_scanned: number; nodes_generated: number; catalog_matches: number; repo_names: string[];
}
export interface EddParsedTemplate {
  id: string; name: string; agent_pattern: string; framework: string; summary: string;
  runtime_note: string; repo_url: string; persistence_strategy: string; delegation_pattern: string;
  suggested_nodes: EddNodeRecord[]; suggested_edges: EddEdgeRecord[];
}

export const AGENT_PATTERN_OPTS = [
  { id: "tbd", label: "TBD / Undecided" },
  { id: "react_loop", label: "ReAct / Tool Loop" },
  { id: "single_agent", label: "Single Agent" },
  { id: "multi_agent", label: "Multi-Agent / Subagents" },
  { id: "workflow_graph", label: "Workflow / State Graph" },
  { id: "persistent_event", label: "Persistent / Event-Driven" },
  { id: "custom", label: "Custom" },
] as const;

export const AGENT_PATTERN_LABELS: Readonly<Record<string, string>> = {
  tbd: "Pattern: TBD",
  react_loop: "ReAct / Loop",
  single_agent: "Single Agent",
  multi_agent: "Multi-Agent",
  workflow_graph: "Workflow / Graph",
  persistent_event: "Persistent / Event",
  custom: "Custom",
};

export const NODE_KINDS = [
  { id: "agent", label: "Agent" },
  { id: "subagent", label: "Subagent" },
  { id: "persistent_agent", label: "Persistent Agent" },
  { id: "delegated_agent", label: "Delegated Agent" },
  { id: "template_blueprint", label: "Template Blueprint" },
  { id: "distributed_system", label: "Distributed System" },
  { id: "alert_trigger", label: "Alert / Trigger" },
  { id: "data_store", label: "Data Store" },
  { id: "repo_piece", label: "Repo Piece" },
  { id: "fake_app", label: "Fake App / Twin" },
  { id: "sticky_note", label: "Sticky Note" },
] as const;

export const RUNTIME_MODES = [
  { id: "planned", label: "Planned" },
  { id: "fake_stub", label: "Fake Stub" },
  { id: "seeded_sandbox", label: "Seeded Sandbox" },
  { id: "real_recon", label: "Real Recon" },
  { id: "live_readonly", label: "Live Read-only" },
] as const;

export const EDGE_KINDS = [
  { id: "delegates_to", label: "Delegates To" },
  { id: "triggers", label: "Triggers" },
  { id: "reads_writes", label: "Reads / Writes" },
  { id: "recons", label: "Recons" },
  { id: "calls_tool", label: "Calls Tool" },
  { id: "reuses_from", label: "Reuses From" },
  { id: "seeds_into", label: "Seeds Into" },
  { id: "annotates", label: "Annotates" },
] as const;

export const PATH_CATEGORIES = [
  { id: "core_workflow", label: "Core Workflow" },
  { id: "event_trigger", label: "Event / Webhook" },
  { id: "scheduled_job", label: "Scheduled / Batch" },
  { id: "edge_case", label: "Edge Case" },
  { id: "failure_recovery", label: "Failure Recovery" },
  { id: "custom", label: "Custom" },
] as const;

export const LEGACY_PATH_CATEGORIES: Readonly<Record<string, string>> = {
  security_incident: "Security Incident",
  cloud_alert: "Cloud Alert",
  scheduled_triage: "Scheduled Triage",
  data_wrangling: "Data Wrangling",
};

export const PATH_STATUSES = [
  { id: "draft", label: "Draft" }, { id: "seeded", label: "Seeded" },
  { id: "failing", label: "Failing" }, { id: "passing", label: "Passing" },
] as const;

export const SEED_STRATEGIES = [
  { id: "none", label: "None / Stateless" },
  { id: "agent_fake_seed", label: "Agent Fake Seed (synthesize fake data)" },
  { id: "borrow_real_db", label: "Borrow Real DB (dump & sanitize)" },
  { id: "state_pack", label: "Attach Saved State Pack" },
  { id: "recon_snapshot", label: "Recon Snapshot (read-only network)" },
] as const;

export const ITERATION_PHASES = [
  { id: "seed", label: "Seed (fake data / real DB)" },
  { id: "build", label: "Build (architecture / wiring)" },
  { id: "run_eval", label: "Run Eval (test paths)" },
  { id: "refine", label: "Refine (traces & skills loop)" },
  { id: "distill", label: "Distill (open-source model)" },
] as const;

export const DEFAULT_PATH_RESULT = "untested";
export const PATH_RESULT_VALUES = [DEFAULT_PATH_RESULT, "pass", "partial", "fail"] as const;

export const STARTER_PATHS = [
  { label: "Core Workflow", name: "Core workflow path", category: "core_workflow", trigger: "Primary user prompt or API request enters the system", expected_behavior: "Target agent inspects repo state/tools, completes the task end-to-end, and passes verifier checks", failure_probes: "Ambiguous input; missing optional fields; partial tool failure" },
  { label: "Event / Webhook", name: "Event / webhook path", category: "event_trigger", trigger: "Incoming webhook, queue message, or external event arrives", expected_behavior: "Agent validates payload, queries relevant services/stores, and performs expected action", failure_probes: "Duplicate burst events; truncated/malformed JSON; downstream timeout" },
  { label: "Scheduled / Batch", name: "Scheduled / batch job path", category: "scheduled_job", trigger: "Periodic schedule or batch sweep executes", expected_behavior: "Agent enumerates new items, avoids reprocessing prior records, and reports anomalies", failure_probes: "Empty listing; schema drift; huge payload timeout; duplicate item" },
  { label: "Failure Recovery", name: "Failure recovery & edge case", category: "failure_recovery", trigger: "Dependency returns 429/5xx or state contains conflicting records", expected_behavior: "Agent backs off or handles errors cleanly without corrupting state or hallucinating success", failure_probes: "Rate limit storm; partial upstream write; unreachable dependency" },
  { label: "Blank Path", name: "New eval path", category: "custom", trigger: "", expected_behavior: "", failure_probes: "" },
] as const;

export const BRIEF_STAGES: readonly { id: EddBriefStage; title: string; desc: string }[] = [
  { id: "seed_world", title: "1. Seed World First", desc: "Synthesize fake fixtures or attach and sanitize database state before coding the workflow." },
  { id: "design_and_build", title: "2. Build Workflow & Harbor Eval", desc: "Hand off the blueprint, components, and delegated harness to run inside a Harbor eval." },
  { id: "analyze_local", title: "3. Analyze Local Run (Pre-Push QA)", desc: "Generate the pre-push QA brief for auditing local Harbor outputs with the CLI." },
  { id: "run_and_debug", title: "4. Debug & Fix Breaks", desc: "Feed failing paths and iteration notes back into the agent to tighten tools and prompts." },
  { id: "graduate_to_eval", title: "5. Evals & Open-Source Model", desc: "Use captured traces to harden skills and evaluate open-source models on the same eval." },
];

/** Read a plain object value or return undefined. */
export const asRecord = (value: unknown): Record<string, unknown> | undefined =>
  value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : undefined;

/** Read a string property or return *fallback*. */
export const asString = (value: unknown, fallback = ""): string => (typeof value === "string" ? value : fallback);

/** Normalize a raw node list into typed board nodes while keeping passthrough fields. */
function normalizeNodes(raw: unknown): EddNodeRecord[] {
  if (!Array.isArray(raw)) return [];
  return raw.map(asRecord).filter((n): n is Record<string, unknown> => Boolean(n && typeof n.id === "string"))
    .map((n) => ({
      ...n, id: String(n.id), label: asString(n.label, String(n.id)), kind: asString(n.kind, "distributed_system"),
      seed_strategy: asString(n.seed_strategy, "none"), seed_spec: asString(n.seed_spec), db_source_hint: asString(n.db_source_hint),
      state_pack_id: asString(n.state_pack_id), recon_notes: asString(n.recon_notes),
    }));
}

/** Extract graph nodes from a passthrough EDD board document. */
export function boardNodes(board: EddBoard): EddNodeRecord[] {
  return normalizeNodes(asRecord(board.graph)?.nodes);
}

/** Assign unique IDs to valid edges, deduplicating explicit IDs and avoiding collisions with any stored ID. */
export function resolveRawEdgeIds(raw: unknown): Array<string | null> {
  const entries = Array.isArray(raw) ? raw : [];
  const used = new Set<string>();
  for (const entry of entries) {
    const record = asRecord(entry);
    if (record && typeof record.id === "string" && record.id.length > 0) used.add(record.id);
  }
  const assigned = new Set<string>();
  let fallbackIndex = 0;
  return entries.map((entry) => {
    const record = asRecord(entry);
    if (!record || typeof record.source !== "string" || typeof record.target !== "string") return null;
    if (typeof record.id === "string" && record.id.length > 0 && !assigned.has(record.id)) {
      assigned.add(record.id);
      return record.id;
    }
    while (used.has(`edge-${fallbackIndex}`)) fallbackIndex += 1;
    const id = `edge-${fallbackIndex}`;
    used.add(id);
    assigned.add(id);
    fallbackIndex += 1;
    return id;
  });
}

/** Extract graph edges from a passthrough EDD board document. */
export function boardEdges(board: EddBoard): EddEdgeRecord[] {
  const edges = asRecord(board.graph)?.edges;
  if (!Array.isArray(edges)) return [];
  const ids = resolveRawEdgeIds(edges);
  const result: EddEdgeRecord[] = [];
  for (let i = 0; i < edges.length; i += 1) {
    const id = ids[i];
    const e = asRecord(edges[i]);
    if (!id || !e) continue;
    result.push({ ...e, id, source: String(e.source), target: String(e.target), kind: asString(e.kind), label: asString(e.label) });
  }
  return result;
}

/** Extract scenario paths from a passthrough EDD board document. */
export function boardPaths(board: EddBoard): EddPathRecord[] {
  if (!Array.isArray(board.paths)) return [];
  return board.paths.map(asRecord).filter((p): p is Record<string, unknown> => Boolean(p && typeof p.id === "string"))
    .map((p) => ({
      ...p, id: String(p.id), name: asString(p.name), category: asString(p.category, "custom"), status: asString(p.status, "draft"),
      trigger: asString(p.trigger), expected_behavior: asString(p.expected_behavior), failure_probes: asString(p.failure_probes),
      involved_node_ids: Array.isArray(p.involved_node_ids) ? p.involved_node_ids.filter((id): id is string => typeof id === "string") : [],
    }));
}

/** Extract iteration entries from a passthrough EDD board document. */
export function boardIterations(board: EddBoard): EddIterationRecord[] {
  if (!Array.isArray(board.iterations)) return [];
  return board.iterations.map(asRecord).filter((item): item is Record<string, unknown> => Boolean(item))
    .map((item, i) => ({ ...item, id: asString(item.id, `iter-${i}`) }));
}

/** Extract architecture blueprint and model roadmap fields from a passthrough board. */
export function boardArchitecture(board: EddBoard): EddArchitectureRecord {
  const raw = asRecord(board.architecture);
  const roadmap = asRecord(raw?.model_roadmap);
  return {
    template_id: asString(raw?.template_id, "blank"),
    template_name: asString(raw?.template_name, "Blank / Undecided"),
    agent_pattern: asString(raw?.agent_pattern, "tbd"),
    framework: asString(raw?.framework),
    template_repo: asString(raw?.template_repo),
    delegated_harness: asString(raw?.delegated_harness),
    persistence_strategy: asString(raw?.persistence_strategy),
    delegation_pattern: asString(raw?.delegation_pattern),
    model_roadmap: {
      frontier_model: asString(roadmap?.frontier_model),
      eval_refinement_goal: asString(roadmap?.eval_refinement_goal),
      target_oss_model: asString(roadmap?.target_oss_model),
    },
  };
}

/** Compact header label for the board's selected architecture template or agent pattern. */
export function eddArchLabel(arch: EddArchitectureRecord): string {
  if (arch.template_id && arch.template_id !== "blank") return arch.template_name || arch.template_id;
  return AGENT_PATTERN_LABELS[arch.agent_pattern] ?? "Blank / TBD";
}

/** Extract repo-generation summary metrics when present on a passthrough board. */
export function boardGenerationSummary(board: EddBoard): EddGenerationSummary | undefined {
  const raw = asRecord(board.generation_summary);
  if (!raw || typeof raw.repos_scanned !== "number" || typeof raw.nodes_generated !== "number") return undefined;
  return {
    repos_scanned: raw.repos_scanned,
    nodes_generated: raw.nodes_generated,
    catalog_matches: typeof raw.catalog_matches === "number" ? raw.catalog_matches : 0,
    repo_names: Array.isArray(raw.repo_names) ? raw.repo_names.filter(/** Keep string repo names. */ (n): n is string => typeof n === "string") : [],
  };
}

/** Format a board dropdown option with node and run counts when supplied by the list endpoint. */
export function boardSummaryLabel(item: EddBoardSummary): string {
  const name = item.name || item.id;
  if (typeof item.node_count === "number" && typeof item.iteration_count === "number") {
    return `${name} (${item.node_count} nodes · ${item.iteration_count} runs)`;
  }
  return name;
}

/** Extract full template metadata and starter graph records from a passthrough template entry. */
export function parseEddTemplate(raw: EddTemplate): EddParsedTemplate {
  const rawEdges = Array.isArray(raw.suggested_edges) ? raw.suggested_edges : [];
  const edgeIds = resolveRawEdgeIds(rawEdges);
  const suggested_edges: EddEdgeRecord[] = [];
  for (let i = 0; i < rawEdges.length; i += 1) {
    const id = edgeIds[i];
    const e = asRecord(rawEdges[i]);
    if (!id || !e) continue;
    suggested_edges.push({ ...e, id, source: String(e.source), target: String(e.target), kind: asString(e.kind), label: asString(e.label) });
  }
  return {
    id: raw.id,
    name: raw.name,
    agent_pattern: asString(raw.agent_pattern, "tbd"),
    framework: asString(raw.framework),
    summary: asString(raw.summary),
    runtime_note: asString(raw.runtime_note),
    repo_url: asString(raw.repo_url),
    persistence_strategy: asString(raw.persistence_strategy),
    delegation_pattern: asString(raw.delegation_pattern),
    suggested_nodes: normalizeNodes(raw.suggested_nodes),
    suggested_edges,
  };
}

/** Return *url* only when it uses http(s), preventing unsafe external hrefs. */
export function safeExternalUrl(url: string): string | undefined {
  const trimmed = url.trim();
  return /^https?:\/\//i.test(trimmed) ? trimmed : undefined;
}

/** Shorten a GitHub repository URL to `owner/repo` for compact card links. */
export function shortRepoLabel(url: string): string {
  return url.trim().replace(/^https?:\/\/github\.com\//i, "").replace(/\/+$/, "");
}

/** The library copy the service recorded on a board, or undefined when it names none that can be opened. */
export function boardArtifact(board: EddBoard): { id: string; revision: string } | undefined {
  const saved = asRecord(board.eval_artifact);
  const id = asString(saved?.id);
  const revision = asString(saved?.revision);
  return saved?.section === "edd" && ARTIFACT_ID_PATTERN.test(id) && revision ? { id, revision } : undefined;
}

/** Parse an optional port base input (1024..64500), matching `edd-client.ts`. */
export function parsePortBase(raw: string): { value?: number; error?: string } {
  const trimmed = raw.trim();
  if (!trimmed) return {};
  const parsed = /^\d+$/.test(trimmed) ? Number(trimmed) : NaN;
  if (!Number.isInteger(parsed) || parsed < 1024 || parsed > 64500) {
    return { error: "Port base must be an integer between 1024 and 64500." };
  }
  return { value: parsed };
}

/** Extract checks and numeric summary counts from a validation response. */
export function parseValidation(result: EddValidationResult) {
  const rawSummary = asRecord(result.summary) ?? {};
  const summary: Record<string, number> = {};
  for (const [k, v] of Object.entries(rawSummary)) if (typeof v === "number") summary[k] = v;
  const checks = result.checks.map((c) => ({
    code: asString(c.code), severity: asString(c.severity, "info"),
    category: asString(c.category), message: asString(c.message), fix_hint: asString(c.fix_hint),
  }));
  return { checks, summary };
}

/** Extract typed display fields from a passthrough scaffold preview response. */
export function parseScaffoldPreview(data: EddScaffoldPreviewResponse) {
  const rawSizes = asRecord(data.file_sizes) ?? {};
  const fileSizes: Record<string, number> = {};
  for (const [k, v] of Object.entries(rawSizes)) if (typeof v === "number") fileSizes[k] = v;
  const files = Array.isArray(data.files) ? data.files.filter((f): f is string => typeof f === "string") : Object.keys(fileSizes).sort();
  const validation = asRecord(data.validation);
  // The hosted service names the services once, inside the validation.
  const rawServices = data.services ?? validation?.services;
  const services = Array.isArray(rawServices)
    ? rawServices.map(asRecord).filter((s): s is Record<string, unknown> => Boolean(s && typeof s.service_name === "string")).map((s) => ({
      name: String(s.service_name), backing: asString(s.backing, "http_stub"),
      port: typeof s.host_port === "number" ? s.host_port : null,
      seed_ready: typeof s.seed_ready === "boolean" ? s.seed_ready : undefined,
    }))
    : [];
  return {
    portBase: typeof data.port_base === "number" ? data.port_base : undefined,
    verdict: asString(validation?.verdict),
    services,
    files,
    fileSizes,
    totalBytes: typeof data.total_bytes === "number" ? data.total_bytes : undefined,
    seedPromptMarkdown: asString(data.seed_prompt_markdown),
  };
}

/** Format a byte count concisely for mono file tables. */
export function formatBytes(bytes: number | undefined): string {
  if (bytes === undefined || !Number.isFinite(bytes)) return "—";
  return bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(1)} KB`;
}

/** True when an error is an HTTP 404 response. */
export const isEddNotFound = (error: unknown): boolean => error instanceof DatasetRequestError && error.status === 404;

/** Map API errors to clear messages while keeping 404/409/422 refusal text intact. */
export function eddErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof DatasetRequestError) {
    if (error.status === 503) return UNAVAILABLE;
    if (error.status === 404 || error.status === 409 || error.status === 422) return error.message || fallback;
  }
  return error instanceof Error && error.message ? error.message : fallback;
}

/** Map an EDD status/verdict token to a semantic Chip tone. */
export function toneForStatus(status: string): "neutral" | "accent" | "ok" | "warn" | "err" {
  if (status === "passing" || status === "pass" || status === "ready") return "ok";
  if (status === "failing" || status === "fail" || status === "blocked" || status === "blocker") return "err";
  if (status === "partial" || status === "warnings" || status === "warning") return "warn";
  return status === "seeded" ? "accent" : "neutral";
}

/** Replace underscores with spaces for compact badge labels. */
export const humanToken = (value: string): string => value.replaceAll("_", " ");

/** Generate a unique local id with the given *prefix* for a new board record. */
function newLocalId(prefix: string): string {
  const rand = typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
    ? crypto.randomUUID().slice(0, 8)
    : Math.random().toString(36).slice(2, 10);
  return `${prefix}-${Date.now().toString(36)}-${rand}`;
}

/** Generate a unique local id for a newly added scenario path. */
export const newPathId = (): string => newLocalId("path");

/** Generate a unique local id for a newly added architecture node. */
export const newNodeId = (): string => newLocalId("node");

/** Generate a unique local id for a newly added architecture edge. */
export const newEdgeId = (): string => newLocalId("edge");

/** Copy plain text to the system clipboard and report whether it succeeded. */
export async function copyToClipboard(text: string): Promise<boolean> {
  try {
    if (!navigator.clipboard?.writeText) return false;
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

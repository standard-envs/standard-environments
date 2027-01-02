import { z } from "zod";

import {
  scopeEvalPlanInputSchema, type EvalPlan, type EvalPlanUpdateInput, type ScopeEvalPlanInput,
} from "@/data/eval-planner-client";

import { newPress } from "./eval-planner-writes";

export type ScopePreset = NonNullable<ScopeEvalPlanInput["preset"]>;
export type NodeChoice = NonNullable<ScopeEvalPlanInput["node_overrides"]>[string];
export type FidelityLevel = "off" | "simplified" | "extended";

/** Three-state component fidelity choices sent to `POST /scope`. */
export const FIDELITY_OPTS: readonly { readonly id: FidelityLevel; readonly label: string }[] = [
  { id: "off", label: "Off" }, { id: "simplified", label: "Simplified" }, { id: "extended", label: "Extended" },
];

/** What a drag or an Add button can put in scope. */
export type ScopeItem =
  | { readonly kind: "app"; readonly catalogId: string; readonly label: string }
  | { readonly kind: "session"; readonly workflowId: string; readonly sessionId: string; readonly label: string }
  | { readonly kind: "node"; readonly nodeId: string; readonly label: string };
type StagedSession = Extract<ScopeItem, { kind: "session" }>;
/** An app keeps one component ID from the press that added it through every retry. */
type StagedApp = Extract<ScopeItem, { kind: "app" }> & { readonly nodeId: string };

/** Partial fields accepted by an immediate `POST /scope` call. */
export interface ImmediateScopePatch {
  readonly preset?: ScopePreset | null;
  readonly capabilities?: readonly string[] | null;
  readonly goal_text?: string | null;
  readonly workflow_id?: string | null;
  readonly session_id?: string | null;
  readonly separate_migration_db?: boolean | null;
  readonly node_overrides?: Readonly<Record<string, NodeChoice>> | null;
  readonly fidelity_overrides?: Readonly<Record<string, FidelityLevel>> | null;
  readonly reset_locks?: boolean;
}

/** Unapplied changes to one draft. An absent field is unchanged and is never sent. */
export interface ScopeEdits {
  /** The version the owner was reading when the first change was made. */
  readonly version: number;
  readonly apps: readonly StagedApp[];
  /** Null removes the saved session. */
  readonly session?: StagedSession | null;
  readonly choices: ReadonlyMap<string, NodeChoice>;
  readonly preset?: ScopePreset;
  readonly capabilities?: readonly string[];
  /** Infer the tracks again from the saved goal, which Apply sends again. */
  readonly infer?: true;
  readonly goal?: string;
  readonly separateDb?: boolean;
  readonly resetLocks?: true;
  /** Components were saved, but the scope request after them was not. */
  readonly scopeDue?: true;
}

export type ScopeAction =
  | { type: "add"; item: StagedApp | Exclude<ScopeItem, { kind: "app" }> }
  | { type: "removeApp"; nodeId: string }
  | { type: "choose"; nodeId: string; choice?: NodeChoice }
  | { type: "set"; fields: Partial<Omit<ScopeEdits, "version" | "apps" | "choices" | "scopeDue">> }
  | { type: "rebase"; plan: EvalPlan; version: number };

/** Start with no changes against the version on screen. */
export function noEdits(version: number): ScopeEdits {
  return { version, apps: [], choices: new Map() };
}

/** How many separate changes Apply scope would send. */
export function countEdits(edits: ScopeEdits): number {
  const fields = [edits.session, edits.preset, edits.capabilities, edits.infer, edits.goal, edits.separateDb, edits.resetLocks];
  return edits.apps.length + edits.choices.size + fields.filter((value) => value !== undefined).length;
}

/** Whether anything is left to apply, counting a scope still owed after its components were saved. */
export function hasUnapplied(edits: ScopeEdits): boolean {
  return countEdits(edits) > 0 || edits.scopeDue === true;
}

const text = z.string().nullish().catch(undefined).transform((value) => value ?? "");
const stringList = z.array(z.string()).nullish().catch(undefined).transform((value) => value ?? []);
const nodeSchema = z.object({
  id: z.string().refine((id) => id.trim() !== ""),
  label: text, kind: text, repo: text, scope: text, fidelity: text,
  scope_track: text, scope_reason: text, provider: text,
  scope_locked: z.boolean().nullish().catch(undefined),
  override: z.object({ match_name: text }).nullish().catch(undefined),
  collector_meta: z.object({
    detected_scripts: stringList,
    reusable_ready: z.boolean().nullish().catch(undefined),
  }).nullish().catch(undefined),
});
const collectorRowSchema = z.object({ status: text });
const savedSchema = z.object({
  graph: z.object({ nodes: z.array(z.unknown()) }).nullish().catch(undefined),
  scope_profile: z.object({
    goal_text: text, preset: text,
    capabilities: z.array(z.string()).nullish().catch(undefined),
    cues: stringList,
    recommended_presets: stringList,
    separate_migration_db: z.boolean().nullish().catch(undefined),
    trace: z.object({ id: z.string(), title: text, workflow_id: text.optional() }).nullish().catch(undefined),
  }).nullish().catch(undefined),
  seed_plan: z.object({
    collectors: z.array(z.unknown()).nullish().catch(undefined),
  }).nullish().catch(undefined),
});

/** One component the owner can scope. */
export interface ScopeNode {
  readonly id: string;
  readonly label: string;
  readonly kind: string;
  readonly repo: string;
  readonly fidelity: string;
  readonly scope?: string;
  readonly scopeTrack?: string;
  readonly scopeReason?: string;
  readonly scopeLocked?: boolean;
  readonly provider?: string;
  readonly detectedScripts?: readonly string[];
  readonly reusableReady?: boolean;
  /** The catalog entry pinned to this component, or empty. */
  readonly appId: string;
}

/** Collector statuses treated as ready, matching eval-planner-seeds.tsx. */
const READY_COLLECTOR_STATUSES: ReadonlySet<string> = new Set([
  "ready_detected", "ready_builtin", "synthetic_fixture",
]);

/** Resolve a node's effective fidelity, treating `out_of_scope` as `off` before explicit fidelity. */
export function nodeFidelity(node: Pick<ScopeNode, "fidelity" | "scope"> | null | undefined): FidelityLevel {
  if (node?.scope === "out_of_scope") return "off";
  if (node?.fidelity === "off" || node?.fidelity === "simplified" || node?.fidelity === "extended") {
    return node.fidelity;
  }
  return "extended";
}

/** Describe what a component's current fidelity produces in the eval gym. */
export function fidelityHint(
  node: Pick<ScopeNode, "kind" | "provider" | "detectedScripts" | "reusableReady">,
  fidelity: FidelityLevel,
): string {
  if (node.kind === "state_collector") {
    if (fidelity === "off") return "Harvester disabled";
    if ((node.detectedScripts?.length ?? 0) > 0) {
      return `Reuses ${node.detectedScripts![0]!.split("/").slice(-2).join("/")}`;
    }
    if (fidelity === "simplified") return "Synthetic JSON / empty schema fixture";
    return node.reusableReady ? "Built-in State Pack capture" : "Needs pre-run / daily harvester script";
  }
  if (fidelity === "off") return "Excluded from build & export";
  if (node.kind === "workflow_ci") {
    return fidelity === "simplified" ? "Timed scripted stub (deploy_run.py pattern)" : "Real isolated workflow / OCR worker";
  }
  if (node.kind === "database") {
    return fidelity === "simplified" ? "Disposable empty local DB (ci-db.sh pattern)" : "Real seeded / migrated Postgres container";
  }
  if (node.kind === "bot_channel" || node.provider === "slack") {
    return fidelity === "simplified" ? "Single-channel stub / fs-grade fault twin" : "AutomationBench 28-action Slack + HTTP/TLS shim";
  }
  return fidelity === "simplified" ? "Deterministic scripted fixture stub" : "Full local emulator / container replica";
}

/** Read the saved components and scope choices, skipping rows with no usable ID. */
export function savedScope(plan: EvalPlan) {
  const saved = savedSchema.safeParse(plan).data;
  const profile = saved?.scope_profile;
  const nodes = (saved?.graph?.nodes ?? []).flatMap((row): ScopeNode[] => {
    const node = nodeSchema.safeParse(row).data;
    if (!node) return [];
    const {
      id, label, kind, repo, scope, fidelity, scope_track, scope_reason,
      scope_locked, provider, override, collector_meta,
    } = node;
    return [{
      id, label: label || id, kind, repo, scope,
      scopeTrack: scope_track,
      scopeReason: scope_reason,
      scopeLocked: scope_locked === true,
      provider,
      detectedScripts: collector_meta?.detected_scripts ?? [],
      reusableReady: collector_meta?.reusable_ready === true,
      appId: override?.match_name ?? "",
      fidelity: nodeFidelity({ scope, fidelity }),
    }];
  });
  const rawCollectors = saved?.seed_plan?.collectors ?? [];
  const collectors = rawCollectors.flatMap((row) => collectorRowSchema.safeParse(row).data ?? []);
  const readyCollectors = collectors.filter((c) => READY_COLLECTOR_STATUSES.has(c.status)).length;
  const savedTrace = profile?.trace;
  return {
    nodes,
    goal: profile?.goal_text ?? "",
    preset: profile?.preset ?? "",
    session: savedTrace ? { ...savedTrace, workflowId: savedTrace.workflow_id ?? "" } : undefined,
    capabilities: profile?.capabilities ?? [],
    cues: profile?.cues ?? [],
    recommendedPresets: profile?.recommended_presets ?? [],
    separateDb: profile?.separate_migration_db ?? false,
    collectorCount: collectors.length,
    readyCollectors,
  };
}
export type SavedScope = ReturnType<typeof savedScope>;

/** Whether the component would be left out, counting an unapplied choice first. */
export function leftOut(node: ScopeNode, edits: ScopeEdits): boolean {
  const choice = edits.choices.get(node.id) ?? node.fidelity;
  return choice === "off" || choice === "out_of_scope";
}

/** Find the saved component an app already is, and the choice that brings it in when it is left out. */
export function savedApp(nodes: readonly ScopeNode[], catalogId: string, edits: ScopeEdits) {
  const node = nodes.find((row) => row.appId === catalogId);
  return node && { node, choice: leftOut(node, edits) ? "in_scope" as const : undefined };
}

/** Replace or clear one component choice without touching the previous map. */
function choose(choices: ScopeEdits["choices"], nodeId: string, choice?: NodeChoice) {
  const next = new Map(choices);
  if (choice) next.set(nodeId, choice);
  else next.delete(nodeId);
  return next;
}

/** Apply one change from a drop, a button or a field. */
export function scopeReducer(edits: ScopeEdits, action: ScopeAction): ScopeEdits {
  switch (action.type) {
    case "add": {
      const { item } = action;
      if (item.kind === "session") return { ...edits, session: item };
      if (item.kind === "node") return { ...edits, choices: choose(edits.choices, item.nodeId, "in_scope") };
      if (edits.apps.some((app) => app.catalogId === item.catalogId)) return edits;
      return { ...edits, apps: [...edits.apps, item] };
    }
    case "removeApp":
      return {
        ...edits, apps: edits.apps.filter((app) => app.nodeId !== action.nodeId), choices: choose(edits.choices, action.nodeId),
      };
    case "choose":
      return { ...edits, choices: choose(edits.choices, action.nodeId, action.choice) };
    case "set":
      return { ...edits, ...action.fields };
    case "rebase": {
      const { nodes, goal } = savedScope(action.plan);
      const ids = new Set(nodes.map((node) => node.id));
      const choices = new Map([...edits.choices].filter(([id]) => ids.has(id)));
      // Staged apps never repeat a catalog ID, so no two reach the same saved component.
      const apps = edits.apps.filter((app) => {
        if (ids.has(app.nodeId)) return false;
        const match = savedApp(nodes, app.catalogId, edits);
        const id = match?.node.id ?? app.nodeId;
        // A choice made on the saved component wins over the one made on the staged app.
        const choice = choices.get(id) ?? edits.choices.get(app.nodeId) ?? match?.choice;
        if (choice) choices.set(id, choice);
        return !match;
      });
      return {
        ...edits, version: action.version, apps, choices, infer: (goal.trim() !== "" && edits.infer) || undefined,
        scopeDue: edits.scopeDue || edits.apps.some((app) => ids.has(app.nodeId)) || undefined,
      };
    }
  }
}

/** The App Library tiers a draft can name as a component; a catalog row carries no marker to derive them from. */
const APP_TIERS: ReadonlySet<string> = new Set(["emulator", "fake_app", "app_library"]);

/** Whether a catalog row is an app the service can resolve from its exact ID. */
export function isApp(row: { catalogId: string; source: string; tier: string }): boolean {
  return row.source === "mcp_servers" && APP_TIERS.has(row.tier) && row.catalogId !== "" && row.catalogId === row.catalogId.trim();
}

const savedGraph = z.object({
  nodes: z.array(z.object({ id: z.string() })),
  edges: z.array(z.object({ id: z.string(), source: z.string(), target: z.string() })),
});

/** Keep every saved row by identity and append the apps, or return null when a saved row cannot be named. */
export function graphWith(plan: EvalPlan, apps: readonly StagedApp[]): EvalPlanUpdateInput["graph"] | null {
  const { data } = savedGraph.safeParse(plan.graph);
  if (!data) return null;
  const nodes = new Set(data.nodes.map(({ id }) => id));
  const edges = new Set(data.edges.map(({ id }) => id));
  const named = ![...nodes, ...edges].some((id) => !id.trim());
  const whole = nodes.size === data.nodes.length && edges.size === data.edges.length;
  if (!named || !whole || data.edges.some(({ source, target }) => !nodes.has(source) || !nodes.has(target))) return null;
  return {
    edges: data.edges,
    nodes: [...data.nodes, ...apps.map(({ nodeId, catalogId, label }) => ({
      id: nodeId, kind: "mcp_server", label, override: { match_name: catalogId }, user_locked: true, fidelity: "extended",
    }))],
  };
}

/** Build a `POST /scope` payload, omitting unset or unintended null fields (except `session_id: null`). */
export function buildScopeRequest(patch: ImmediateScopePatch, version: number): ScopeEvalPlanInput {
  return {
    ...newPress(version),
    ...(patch.workflow_id ? { workflow_id: patch.workflow_id } : {}),
    ...(patch.session_id !== undefined && { session_id: patch.session_id }),
    ...(patch.preset ? { preset: patch.preset } : {}),
    ...(patch.capabilities ? { capabilities: [...patch.capabilities] } : {}),
    ...(patch.goal_text !== undefined && patch.goal_text !== null ? { goal_text: patch.goal_text } : {}),
    ...(typeof patch.separate_migration_db === "boolean" ? { separate_migration_db: patch.separate_migration_db } : {}),
    ...(patch.node_overrides ? { node_overrides: { ...patch.node_overrides } } : {}),
    ...(patch.fidelity_overrides ? { fidelity_overrides: { ...patch.fidelity_overrides } } : {}),
    ...(patch.reset_locks === true ? { reset_locks: true } : {}),
    auto_convert: true,
  };
}

/**
 * Send the changed fields alone, so the service keeps or infers the rest; a goal sent again is inferred from again.
 * A null session clears the saved one, as a blank ID does.
 */
export function scopeRequest(edits: ScopeEdits, version: number, savedGoal: string): ScopeEvalPlanInput {
  const { session, choices, preset, capabilities, separateDb, resetLocks } = edits;
  // The choice stays beside a staged session: the service infers the same tracks, and it still counts if the session is removed.
  const goal = edits.goal ?? (edits.infer && savedGoal);
  return {
    ...newPress(version),
    ...(session && { workflow_id: session.workflowId, session_id: session.sessionId }),
    ...(session === null && { session_id: null }),
    ...(preset && { preset }),
    ...(capabilities && { capabilities: [...capabilities] }),
    ...(goal !== undefined && { goal_text: goal }),
    ...(separateDb !== undefined && { separate_migration_db: separateDb }),
    ...(choices.size > 0 && { node_overrides: Object.fromEntries(choices) }),
    ...(resetLocks && { reset_locks: true }),
    auto_convert: true,
  };
}

const trackRow = z.object({
  id: z.string(),
  title: z.string(),
  action_chain: text,
  description: text,
});
const presetRow = z.object({
  id: scopeEvalPlanInputSchema.shape.preset.unwrap().unwrap(),
  title: z.string(),
  summary: text,
  capabilities: z.array(z.string()).catch([]),
  separate_migration_db: z.boolean().catch(false),
});

/** Keep the catalog's presets and tracks that the scope request accepts. */
export function scopeOptions(catalog: Record<string, unknown> | undefined) {
  const scope = z.object({ presets: z.array(z.unknown()), tracks: z.array(z.unknown()) }).safeParse(catalog?.scope).data;
  return {
    presets: (scope?.presets ?? []).flatMap((row) => presetRow.safeParse(row).data ?? []),
    tracks: (scope?.tracks ?? []).flatMap((row) => trackRow.safeParse(row).data ?? []),
  };
}

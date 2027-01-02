"use client";

import { ArrowRight, Ban, Check, HardDriveDownload, RefreshCw, Send, StickyNote, Wrench } from "lucide-react";
import { useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { Chip, type ChipProps } from "@/components/ui/chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import { Failure } from "@/components/workflow-refinement";
import {
  convertEvalPlan, scopeEvalPlan, updateEvalPlan,
  type ConvertEvalPlanInput, type EvalPlan, type EvalPlanUpdateInput, type ScopeEvalPlanInput,
} from "@/data/eval-planner-client";
import { cn } from "@/lib/utils";

import { newPress, outdated, plannerWriteFailure, receiptFor, UnexpectedVersionError, type DraftWrites } from "./eval-planner-writes";

/** Fidelity value accepted by scope overrides. */
export type FidelityChoice = "extended" | "simplified" | "off";

/** One ranked candidate shown for match comparison and `Use this`. */
export interface ConversionCandidate {
  id: string; name: string; tier: string; suite: string; path: string;
  quality_rating: string; fit_note: string; description: string;
}

/** Props injected by the parent Eval Planner shell. */
export interface EvalPlannerConversionProps {
  plan: EvalPlan;
  onRecompute?: () => void;
  busy?: boolean;
  /** Hold the recompute while another change to the draft is pending or unapplied. */
  held?: boolean;
  onOpenBrief?: (stage?: "scaffold_gaps") => void;
  onFocusNode?: (nodeId: string) => void;
  onOpenScope?: () => void;
  onOpenSeeds?: () => void;
  onApplyScope?: (patch: { fidelity_overrides: Record<string, FidelityChoice> }) => void;
  onOverrideMatch?: (nodeId: string, candidate: ConversionCandidate) => void;
  /** Optional version and write helper to persist overrides and fidelity directly. */
  planVersion?: number;
  writes?: DraftWrites;
  onReload?: () => void;
}

type Tone = ChipProps["tone"];
type HumanNote = { note_id: string; note_kind: string; label: string; text: string; edge_label: string; target_labels: string[] };
type ManualLink = { edge_id: string; source_label: string; label: string; target_label: string };
type ExcludedItem = { node_id: string; label: string; kind: string; scope_track: string; scope_reason: string };
type ConversionItem = {
  node_id: string; label: string; kind: string; provider: string; fidelity: string; resolution: string;
  match_source: string; match_name: string; match_path: string; method: string; intercept_mode: string;
  hardcoded_host: string; missing_methods: string[]; gaps: string[]; wiring_notes: string[];
  prompt_notes: string[]; conflict_notes: string[]; human_notes: HumanNote[]; summary: string;
  needs_agent_action: boolean; candidates: ConversionCandidate[];
};
type WriteErrorState = {
  planId: string; expectedVersion: number; error: unknown; customMessage?: string;
  retry?:
    | { kind: "update"; nodeId: string; matchName: string; body: EvalPlanUpdateInput }
    | { kind: "convert"; nodeId: string; matchName: string; body: ConvertEvalPlanInput }
    | { kind: "scope"; body: ScopeEvalPlanInput };
};

const RESOLUTION_META = new Map<string, readonly [string, Tone]>([
  ["reuse_emulator", ["Emulator", "ok"]],
  ["reuse_gym_component", ["Gym component", "ok"]],
  ["keep_real_container", ["Real container", "accent"]],
  ["extend_existing_fake", ["Extend fake", "warn"]],
  ["build_new_fake", ["Build new fake", "err"]],
  ["runtime_boundary", ["Runtime boundary", "neutral"]],
]);
const FIDELITY_META = new Map<string, readonly [string, Tone]>([
  ["extended", ["Extended", "accent"]],
  ["simplified", ["Simplified", "warn"]],
  ["off", ["off", "neutral"]],
]);
const QUALITY_BADGE = new Map<string, readonly [Tone, string]>([
  ["strong", ["ok", "Strong fit"]], ["partial", ["warn", "Partial"]],
  ["domain_only", ["neutral", "Narrow domain"]], ["schema_only", ["err", "Schema only"]], ["unusable", ["err", "Stub"]],
]);
const NOTE_KIND_LABELS = new Map<string, string>([
  ["replace_behavior", "Replace behavior"], ["expected_state", "Expected state"],
  ["state_grabber", "State grabber"], ["wiring", "Wiring"],
]);
const REUSED_RESOLUTIONS = new Set(["reuse_emulator", "reuse_gym_component"]);
const CONTAINER_RESOLUTIONS = new Set(["keep_real_container", "runtime_boundary"]);

/** Accept non-null objects other than arrays. */
function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

/** Return a trimmed string or empty string. */
function asText(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

/** Return a non-negative finite number or null. */
function asCount(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

/** Count each invalid row or supplied non-array, leaving omitted lists empty. */
function parseList<T>(raw: unknown, parse: (row: unknown) => T | null): { items: T[]; dropped: number } {
  if (!Array.isArray(raw)) return { items: [], dropped: raw === undefined ? 0 : 1 };
  const items = raw.flatMap((row) => {
    const parsed = parse(row);
    return parsed ? [parsed] : [];
  });
  return { items, dropped: raw.length - items.length };
}

/** Map a resolution key to its display label and Chip tone. */
function resolutionChip(key: string): readonly [string, Tone] {
  return RESOLUTION_META.get(key) ?? [key || "Unknown", "neutral"];
}

/** Format a note kind safely without prototype lookups. */
function noteKindLabel(kind: string): string {
  return NOTE_KIND_LABELS.get(kind) ?? (kind ? kind.replaceAll("_", " ") : "replace behavior");
}

/** Keep attached or top-level human notes with a label, text, or target. */
function parseHumanNote(row: unknown): HumanNote | null {
  if (!isRecord(row)) return null;
  const label = asText(row.label), text = asText(row.text), target_labels = parseList(row.target_labels, asText).items;
  if (!label && !text && target_labels.length === 0) return null;
  return { note_id: asText(row.note_id), note_kind: asText(row.note_kind), label, text, edge_label: asText(row.edge_label), target_labels };
}

/** Keep user-drawn canvas links that name both endpoints. */
function parseManualLink(row: unknown): ManualLink | null {
  if (!isRecord(row)) return null;
  const source_label = asText(row.source_label), target_label = asText(row.target_label);
  if (!source_label || !target_label) return null;
  return { edge_id: asText(row.edge_id), source_label, label: asText(row.label) || "connects to", target_label };
}

/** Keep ranked candidates with an ID or name and fit metadata. */
function parseCandidate(row: unknown): ConversionCandidate | null {
  if (!isRecord(row)) return null;
  const id = asText(row.id), name = asText(row.name);
  if (!id && !name) return null;
  return {
    id, name, tier: asText(row.tier), suite: asText(row.suite),
    path: asText(row.path), quality_rating: asText(row.quality_rating), fit_note: asText(row.fit_note), description: asText(row.description),
  };
}

/** Classify a component from its action flag or readable gap evidence. */
function parseItem(row: unknown): ConversionItem | null {
  if (!isRecord(row)) return null;
  const nodeId = asText(row.node_id);
  const label = asText(row.label);
  if (!nodeId && !label) return null;
  const gaps = parseList(row.gaps, asText);
  const methods = parseList(row.missing_methods, asText);
  const action = typeof row.needs_agent_action === "boolean" ? row.needs_agent_action : null;
  const hasGap = gaps.items.length > 0 || methods.items.length > 0;
  if (action === null && !hasGap && (gaps.dropped || methods.dropped)) return null;
  return {
    node_id: nodeId || label, label: label || nodeId,
    kind: asText(row.kind), provider: asText(row.provider),
    fidelity: asText(row.fidelity) || "extended", resolution: asText(row.resolution),
    match_source: asText(row.match_source), match_name: asText(row.match_name), match_path: asText(row.match_path),
    method: asText(row.method), intercept_mode: asText(row.intercept_mode), hardcoded_host: asText(row.hardcoded_host),
    missing_methods: methods.items, gaps: gaps.items,
    wiring_notes: parseList(row.wiring_notes, asText).items, prompt_notes: parseList(row.prompt_notes, asText).items,
    conflict_notes: parseList(row.conflict_notes, asText).items, human_notes: parseList(row.human_notes, parseHumanNote).items,
    summary: asText(row.summary), needs_agent_action: action ?? hasGap, candidates: parseList(row.candidates, parseCandidate).items,
  };
}

/** Parse one out-of-scope row from `conversion.excluded_items`. */
function parseExcluded(row: unknown): ExcludedItem | null {
  if (!isRecord(row)) return null;
  const nodeId = asText(row.node_id);
  const label = asText(row.label);
  if (!nodeId && !label) return null;
  return {
    node_id: nodeId || label, label: label || nodeId,
    kind: asText(row.kind), scope_track: asText(row.scope_track), scope_reason: asText(row.scope_reason),
  };
}

/** Parse conversion lists, counts, directives, and dropped entry count. */
function parseConversion(raw: unknown) {
  if (!isRecord(raw)) return null;
  const parsedItems = parseList(raw.items, parseItem);
  const parsedExcluded = parseList(raw.excluded_items, parseExcluded);
  const fidRaw = isRecord(raw.fidelity_counts) ? raw.fidelity_counts : null;
  const catRaw = isRecord(raw.catalog_counts) ? raw.catalog_counts : null;
  return {
    items: parsedItems.items,
    excluded_items: parsedExcluded.items,
    excluded_count: asCount(raw.excluded_count) ?? parsedExcluded.items.length,
    in_scope_count: asCount(raw.in_scope_count) ?? parsedItems.items.length,
    extended_count: asCount(fidRaw?.extended) ?? parsedItems.items.filter((i) => i.fidelity !== "simplified").length,
    simplified_count: asCount(fidRaw?.simplified) ?? parsedItems.items.filter((i) => i.fidelity === "simplified").length,
    total_indexed: asCount(catRaw?.total_indexed) ?? (Array.isArray(raw.available_emulators) ? raw.available_emulators.length : 0),
    gyms_count: Array.isArray(raw.available_gyms) ? raw.available_gyms.length : 0,
    human_notes: parseList(raw.human_notes, parseHumanNote).items,
    manual_connections: parseList(raw.manual_connections, parseManualLink).items,
    dropped_count: parsedItems.dropped + parsedExcluded.dropped,
  };
}

/** Build a minimal graph patch pinning `match_name` without `match_path` or dropping rows. */
// Review note: T2S planner_records.merge_graph dumps with exclude_unset=True and merges by id, so omitted node fields stay intact.
export function graphWithMatchOverride(plan: EvalPlan, nodeId: string, matchName: string): EvalPlanUpdateInput["graph"] | null {
  if (!isRecord(plan.graph) || !Array.isArray(plan.graph.nodes) || !Array.isArray(plan.graph.edges)) return null;
  const nodes: Array<Record<string, unknown>> = [], nodeIds = new Set<string>();
  let found = false;
  for (const row of plan.graph.nodes) {
    const id = isRecord(row) ? asText(row.id) : "";
    if (!id || nodeIds.has(id)) return null;
    nodeIds.add(id);
    if (id !== nodeId) { nodes.push({ id }); continue; }
    found = true;
    const priorRes = isRecord(row) && isRecord(row.override) ? asText(row.override.resolution) : "";
    nodes.push({ id, override: { ...(priorRes ? { resolution: priorRes } : {}), match_name: matchName }, user_locked: true });
  }
  if (!found) return null;
  const edges: Array<{ id: string; source: string; target: string }> = [], edgeIds = new Set<string>();
  for (const row of plan.graph.edges) {
    if (!isRecord(row)) return null;
    const id = asText(row.id), source = asText(row.source), target = asText(row.target);
    if (!id || edgeIds.has(id) || !nodeIds.has(source) || !nodeIds.has(target)) return null;
    edgeIds.add(id);
    edges.push({ id, source, target });
  }
  return { nodes, edges };
}

/** Read the active preset id from `plan.scope_profile` for the excluded banner. */
function activePreset(plan: EvalPlan): string {
  return (isRecord(plan.scope_profile) ? asText(plan.scope_profile.preset) : "") || "smart_default";
}

/** Render one summary stat tile inside `TileGrid`. */
function SummaryTile({ label, value, tone = "text-text" }: { label: string; value: number; tone?: string }) {
  return (
    <Tile className="gap-1 p-4">
      <span className={cn("font-mono text-[24px] font-medium tabular-nums", tone)}>{value}</span>
      <span className="text-[12px] text-muted">{label}</span>
    </Tile>
  );
}

/** Render the component label button (when `onFocusNode` is given) and optional ID subtitle. */
function NodeIdentity({ item, onFocusNode }: { item: ConversionItem; onFocusNode?: (nodeId: string) => void }) {
  return (
    <>
      {onFocusNode ? (
        <Button type="button" variant="default" size="sm" onClick={() => onFocusNode(item.node_id)}>{item.label}</Button>
      ) : <strong className="text-text">{item.label}</strong>}
      {item.node_id !== item.label ? <div className="mt-0.5 font-mono text-[11px] text-muted">{item.node_id}</div> : null}
    </>
  );
}

/** Render one sticky note's kind chip, targets, label, edge label, and text. */
function HumanNoteContent({ note, compact = false }: { note: HumanNote; compact?: boolean }) {
  const empty = !note.label && !note.text;
  return (
    <div className={cn("flex min-w-0 flex-wrap items-center gap-1.5", compact ? "text-[12px]" : "text-[12.5px]")}>
      <Chip tone="warn">{compact ? <StickyNote size={10} /> : null} {noteKindLabel(note.note_kind)}</Chip>
      {note.target_labels.length > 0 ? <><strong>{note.target_labels.join(", ")}</strong> →</> : null}
      {note.label ? <strong className="break-words text-text">{note.label}</strong> : null}
      {note.edge_label ? <span className="font-mono text-[10.5px] text-faint">{note.edge_label}</span> : null}
      {note.text ? <span className="break-words text-text">{note.text}</span> : null}
      {empty ? <em className="text-muted">(empty sticky note)</em> : null}
    </div>
  );
}

/** Render inline sticky notes attached to one conversion row. */
function HumanNotesCallout({ notes }: { notes: readonly HumanNote[] }) {
  if (notes.length === 0) return null;
  return (
    <div className="mb-2 grid gap-1 rounded-lg bg-warn-dim/50 px-2.5 py-2 text-[12px]">
      {notes.map((hn, index) => <HumanNoteContent key={`${hn.note_id || hn.label}:${index}`} note={hn} compact />)}
    </div>
  );
}

/** Render fidelity badge with optional toggle and `Off` actions. */
function FidelityChip({ item, onSetFidelity, disabled }: {
  item: ConversionItem; onSetFidelity?: (nodeId: string, fidelity: FidelityChoice) => void; disabled: boolean;
}) {
  const fid = item.fidelity || "extended";
  const nextFid: FidelityChoice = fid === "simplified" ? "extended" : "simplified";
  const [fidLabel, tone] = FIDELITY_META.get(fid) ?? [fid, "neutral"];
  return (
    <div className="mt-1.5 flex flex-wrap items-center gap-1">
      <Chip tone={tone}>{fidLabel}</Chip>
      {onSetFidelity ? (
        <>
          <Button type="button" variant="default" size="sm" disabled={disabled}
            onClick={() => onSetFidelity(item.node_id, nextFid)} title={`Switch ${item.label} to ${nextFid}`}>
            Switch to {nextFid}
          </Button>
          <Button type="button" variant="ghost" size="sm" disabled={disabled}
            onClick={() => onSetFidelity(item.node_id, "off")} title={`Exclude ${item.label} from this eval`}>
            <Ban size={10} /> Off
          </Button>
        </>
      ) : null}
    </div>
  );
}

/** Render candidate comparison rows with quality badges and `Use this` action. */
function CandidateCompare({ item, onSelectCandidate, disabled }: {
  item: ConversionItem; onSelectCandidate?: (nodeId: string, candidate: ConversionCandidate) => void; disabled: boolean;
}) {
  if (item.candidates.length === 0) return null;
  return (
    <div className="mt-2 grid gap-1.5 border-t border-border-soft pt-2">
      {item.candidates.map((cand, index) => {
        const isSelected = Boolean(cand.id) && item.match_name === cand.id;
        const [qTone, qLabel] = QUALITY_BADGE.get(cand.quality_rating) ?? QUALITY_BADGE.get("partial")!;
        const detail = cand.fit_note || cand.description;
        return (
          <div key={`${cand.id || cand.name}:${index}`}
            className={cn("flex min-w-0 items-start justify-between gap-2 rounded-lg px-2.5 py-1.5 text-[12px]", isSelected ? "bg-accent-dim/50" : "bg-elev")}>
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-1.5">
                <strong className="font-mono text-text">{cand.id || cand.name}</strong>
                <Chip tone={qTone}>{qLabel}</Chip>
                {cand.suite || cand.tier ? <Chip tone="neutral">{cand.suite || cand.tier}</Chip> : null}
              </div>
              {detail ? <p className="mt-0.5 break-words text-muted">{detail}</p> : null}
            </div>
            {onSelectCandidate && cand.id && cand.tier !== "provenance_only" ? (
              <Button type="button" variant={isSelected ? "primary" : "default"} size="sm" className="shrink-0"
                disabled={disabled || isSelected} onClick={() => onSelectCandidate(item.node_id, cand)}>
                {isSelected ? <><Check size={11} /> Selected</> : "Use this"}
              </Button>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}

/** Frame one conversion section card with its heading, optional action, and scrollable table. */
function TableCard({ title, label, count, action, headers, children }: {
  title: ReactNode; label: string; count: number; action?: ReactNode; headers: readonly string[]; children: ReactNode;
}) {
  return (
    <section className="surface-card grid min-w-0 gap-3 rounded-2xl p-5">
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
        <h3 className="flex min-w-0 items-center gap-1.5 text-[14px] font-semibold text-text">{title} ({count})</h3>
        {action}
      </div>
      <div className="overflow-x-auto rounded-lg border border-border-soft">
        <table aria-label={label} className="w-full min-w-[44rem] border-collapse text-left text-[12.5px]">
          <thead>
            <tr className="border-b border-border-soft text-[11px] font-semibold uppercase tracking-[0.06em] text-muted">
              {headers.map((text) => <th key={text} className="px-3 py-2">{text}</th>)}
            </tr>
          </thead>
          <tbody className="divide-y divide-border-soft align-top">{children}</tbody>
        </table>
      </div>
    </section>
  );
}

/** Render bullet lists for gaps, conflict notes, wiring notes, and prompt notes. */
function ItemNotes({ item, showGaps }: { item: ConversionItem; showGaps: boolean }) {
  const hasAny = (showGaps && (item.gaps.length > 0 || item.prompt_notes.length > 0))
    || item.conflict_notes.length > 0 || item.wiring_notes.length > 0;
  if (!hasAny) return null;
  return (
    <ul className="grid gap-1 text-[12px]">
      {showGaps ? item.gaps.map((g, i) => <li key={`g-${i}`} className="break-words text-text">{g}</li>) : null}
      {item.conflict_notes.map((c, i) => <li key={`c-${i}`} className="break-words text-warn"><strong>Conflict:</strong> {c}</li>)}
      {item.wiring_notes.map((w, i) => <li key={`w-${i}`} className="break-words text-muted">{w}</li>)}
      {showGaps ? item.prompt_notes.map((p, i) => <li key={`p-${i}`} className="break-words text-warn"><strong>Prompt note:</strong> {p}</li>) : null}
    </ul>
  );
}

/** Render the Convert & Gaps 4-table parity view with optional direct write actions. */
export function EvalPlannerConversion({
  plan, onRecompute, busy = false, held = false, onOpenBrief, onFocusNode,
  onOpenScope, onOpenSeeds, onApplyScope, onOverrideMatch, planVersion, writes, onReload,
}: EvalPlannerConversionProps) {
  const [writeError, setWriteError] = useState<WriteErrorState | null>(null);
  const activeError = writeError && writeError.planId === plan.id ? writeError : null;
  const stale = Boolean(activeError && planVersion !== undefined && outdated(activeError.error, planVersion));
  const pending = writes?.pending.has(plan.id) ?? false;
  const locked = busy || held || pending || stale;
  const canWrite = planVersion !== undefined && Boolean(writes);
  const canOverride = Boolean(onOverrideMatch || canWrite);
  const canFidelity = Boolean(onApplyScope || canWrite);
  const conversion = parseConversion(plan.conversion);

  /** Persist a candidate override with update then convert, retrying convert alone if needed. */
  async function saveOverride(
    nodeId: string, matchName: string,
    replay?: Extract<NonNullable<WriteErrorState["retry"]>, { kind: "update" | "convert" }>,
  ) {
    if (!writes || planVersion === undefined || !writes.claim(plan.id, "override")) return;
    setWriteError(null);
    let convertBody: ConvertEvalPlanInput | null = null;
    try {
      if (replay?.kind === "convert") {
        convertBody = replay.body;
      } else {
        const graph = replay?.kind === "update" ? undefined : graphWithMatchOverride(plan, nodeId, matchName);
        const updateBody = replay?.kind === "update" ? replay.body : graph ? { ...newPress(planVersion), graph } : null;
        if (!updateBody) {
          setWriteError({
            planId: plan.id, expectedVersion: planVersion, error: new Error("Invalid graph"),
            customMessage: "Cannot save override because the draft graph has missing or duplicate IDs.",
          });
          return;
        }
        try {
          const updated = receiptFor(plan.id, await updateEvalPlan(plan.id, updateBody));
          if (updated.version !== updateBody.expected_version + 1) throw new UnexpectedVersionError(updated.version);
          writes.install(updated);
          convertBody = newPress(updated.version);
        } catch (error) {
          setWriteError({ planId: plan.id, expectedVersion: updateBody.expected_version, error, retry: { kind: "update", nodeId, matchName, body: updateBody } });
          writes.refresh(plan.id);
          return;
        }
      }
      try {
        writes.install(receiptFor(plan.id, await convertEvalPlan(plan.id, convertBody)));
      } catch (error) {
        setWriteError({
          planId: plan.id, expectedVersion: convertBody.expected_version, error,
          customMessage: "Override saved, but gaps are out of date. Retry to recompute.",
          retry: { kind: "convert", nodeId, matchName, body: convertBody },
        });
        writes.refresh(plan.id);
      }
    } finally {
      writes.release(plan.id);
    }
  }

  /** Persist a per-row fidelity or `off` override through `scopeEvalPlan`. */
  async function saveFidelity(nodeId: string, fidelity: FidelityChoice, replay?: Extract<NonNullable<WriteErrorState["retry"]>, { kind: "scope" }>) {
    if (!writes || planVersion === undefined || !writes.claim(plan.id, "scope")) return;
    setWriteError(null);
    const body: ScopeEvalPlanInput = replay?.body ?? { ...newPress(planVersion), fidelity_overrides: { [nodeId]: fidelity }, auto_convert: true };
    try {
      writes.install(receiptFor(plan.id, await scopeEvalPlan(plan.id, body)));
    } catch (error) {
      setWriteError({ planId: plan.id, expectedVersion: body.expected_version, error, retry: { kind: "scope", body } });
      writes.refresh(plan.id);
    } finally {
      writes.release(plan.id);
    }
  }

  /** Dispatch candidate selection to the parent callback or built-in write helper. */
  function handleOverride(nodeId: string, candidate: ConversionCandidate) {
    if (onOverrideMatch) {
      onOverrideMatch(nodeId, candidate);
    } else if (canWrite) {
      void saveOverride(nodeId, candidate.id);
    }
  }
  /** Dispatch fidelity change to the parent callback or built-in write helper. */
  function handleFidelity(nodeId: string, fidelity: FidelityChoice) {
    if (onApplyScope) {
      onApplyScope({ fidelity_overrides: { [nodeId]: fidelity } });
    } else if (canWrite) {
      void saveFidelity(nodeId, fidelity);
    }
  }
  /** Replay the failed update, convert, or scope request verbatim. */
  function handleRetry() {
    const retry = activeError?.retry;
    if (!retry) return;
    if (retry.kind === "scope") {
      const [entry] = Object.entries(retry.body.fidelity_overrides ?? {});
      if (entry) void saveFidelity(entry[0], entry[1], retry);
    } else void saveOverride(retry.nodeId, retry.matchName, retry);
  }

  const headerTitle = (
    <div className="flex min-w-0 flex-wrap items-baseline gap-2">
      <h2 className="min-w-0 break-words text-[15px] font-semibold text-text">{plan.name}</h2>
      <span className="font-mono text-[11px] text-faint">{plan.id}</span>
      <span className="text-[12px] text-muted">Step 2 · Convert &amp; Build Plan</span>
    </div>
  );

  const failureInfo = activeError ? plannerWriteFailure(activeError.error) : null;
  const superseded = Boolean(activeError && planVersion !== undefined && planVersion > activeError.expectedVersion);
  const canRetry = Boolean(
    activeError?.retry && failureInfo?.recovery === "retry" && !stale
    && (activeError.retry.kind !== "convert" || !superseded),
  );
  const canReload = Boolean((failureInfo?.recovery === "reload" || (activeError && superseded && !canRetry)) && (onReload || writes));
  const errorBanner = activeError ? (
    <div role="alert" className="flex flex-wrap items-center gap-2 rounded-xl bg-err-dim px-3 py-2 text-[12.5px] text-err">
      <span>{activeError.customMessage ?? failureInfo?.message ?? ""}</span>
      {canRetry ? <Button type="button" variant="secondary" size="sm" disabled={pending} onClick={handleRetry}>Retry</Button> : null}
      {canReload ? <Button type="button" variant="secondary" size="sm" onClick={() => { setWriteError(null); if (onReload) onReload(); else writes?.refresh(plan.id); }}>Reload draft</Button> : null}
      <Button type="button" variant="ghost" size="sm" onClick={() => setWriteError(null)}>Dismiss</Button>
    </div>
  ) : null;

  if (!conversion) {
    return (
      <section aria-label="Eval Planner conversion" className="grid min-w-0 gap-4">
        <header className="flex min-w-0 flex-wrap items-start justify-between gap-3">
          {headerTitle}
          {onRecompute ? <Button type="button" variant="secondary" disabled={locked} onClick={onRecompute}><RefreshCw size={13} /> Recompute conversion</Button> : null}
        </header>
        {errorBanner}
        <div className="surface-card grid min-w-0 justify-items-start gap-3 rounded-2xl p-6">
          <h3 className="text-[15px] font-semibold text-text">No conversion generated yet</h3>
          <p className="max-w-[65ch] text-[13px] text-muted">
            Run conversion to match every in-scope component against emulators, Gym Templates, real containers, and pre-run state harvesters.
          </p>
          {onRecompute ? <Button type="button" variant="primary" disabled={locked} onClick={onRecompute}><RefreshCw size={13} /> Convert to Eval Apps Plan</Button> : null}
        </div>
      </section>
    );
  }

  const gaps = conversion.items.filter((i) => i.needs_agent_action);
  const collectors = conversion.items.filter((i) => i.kind === "state_collector" && !i.needs_agent_action);
  const reused = conversion.items.filter((i) => i.kind !== "state_collector" && REUSED_RESOLUTIONS.has(i.resolution));
  const containers = conversion.items.filter((i) => CONTAINER_RESOLUTIONS.has(i.resolution));
  const other = conversion.items.filter((i) =>
    !i.needs_agent_action && i.kind !== "state_collector"
    && !REUSED_RESOLUTIONS.has(i.resolution) && !CONTAINER_RESOLUTIONS.has(i.resolution));

  return (
    <section aria-label="Eval Planner conversion" className="grid min-w-0 gap-4">
      <header className="flex min-w-0 flex-wrap items-start justify-between gap-3">
        <div className="grid min-w-0 gap-0.5">
          {headerTitle}
          <p className="text-[12px] text-muted">
            Built from <strong className="tabular-nums">{conversion.extended_count} Extended</strong> +{" "}
            <strong className="tabular-nums">{conversion.simplified_count} Simplified</strong> selections · matched against{" "}
            <span className="tabular-nums">{conversion.total_indexed.toLocaleString()}</span> indexed local apps &amp; tools &amp;{" "}
            <span className="tabular-nums">{conversion.gyms_count}</span> Gym Templates
          </p>
        </div>
        {onRecompute || onOpenBrief ? (
          <div className="flex flex-wrap items-center gap-2">
            {onRecompute ? <Button type="button" variant="default" disabled={locked} onClick={onRecompute}><RefreshCw size={13} /> Recompute conversion</Button> : null}
            {onOpenBrief ? <Button type="button" variant="primary" onClick={() => onOpenBrief("scaffold_gaps")}><Send size={13} /> Agent Brief: Scaffold &amp; Wire Gaps</Button> : null}
          </div>
        ) : null}
      </header>

      {conversion.dropped_count > 0 ? <Failure text={`${conversion.dropped_count} conversion ${conversion.dropped_count === 1 ? "entry" : "entries"} could not be displayed.`} /> : null}
      {errorBanner}
      {conversion.excluded_count > 0 ? (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-elev px-3.5 py-2.5 text-[12.5px] text-text">
          <span>
            Showing <strong className="tabular-nums">{conversion.in_scope_count} active</strong> components (
            <strong className="tabular-nums">{conversion.extended_count}</strong> extended, <strong className="tabular-nums">{conversion.simplified_count}</strong> simplified).{" "}
            <strong className="tabular-nums">{conversion.excluded_count}</strong> components are toggled <code className="font-mono">Off</code> by <code className="font-mono">{activePreset(plan)}</code>.
          </span>
          {onOpenScope ? <Button type="button" variant="default" size="sm" onClick={onOpenScope}>Edit Scope &amp; Fidelity</Button> : null}
        </div>
      ) : null}
      {conversion.human_notes.length > 0 || conversion.manual_connections.length > 0 ? (
        <section aria-label="Human Canvas Directives & Custom Links" className="grid min-w-0 gap-2 rounded-2xl border border-warn/40 bg-warn-dim/40 p-5">
          <h3 className="flex items-center gap-1.5 text-[14px] font-semibold text-warn">
            <StickyNote size={14} /> Human Canvas Directives &amp; Custom Links (<span className="tabular-nums">{conversion.human_notes.length}</span> notes · <span className="tabular-nums">{conversion.manual_connections.length}</span> links)
          </h3>
          <ul className="grid gap-1.5 text-[12.5px] text-text">
            {conversion.human_notes.map((hn, index) => (
              <li key={`${hn.note_id || hn.label}:${index}`}>
                <HumanNoteContent note={hn} />
              </li>
            ))}
            {conversion.manual_connections.map((mc, index) => (
              <li key={`${mc.edge_id || mc.source_label}:${index}`} className="flex flex-wrap items-center gap-1.5">
                <Chip tone="accent">Link</Chip><strong>{mc.source_label}</strong> —({mc.label})→ <strong>{mc.target_label}</strong>
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      <section aria-label="Conversion summary">
        <TileGrid>
          <SummaryTile label="Reused Emulators / Gym Parts" value={reused.length} />
          <SummaryTile label="Ready State Harvesters" value={collectors.length} tone="text-cost" />
          <SummaryTile label="Real / Ephemeral Containers" value={containers.length} />
          <SummaryTile label="Fakes / Harvesters to Build" value={gaps.length} tone={gaps.length ? "text-err" : "text-ok"} />
          {other.length > 0 ? <SummaryTile label="Other Resolved Components" value={other.length} /> : null}
        </TileGrid>
      </section>

      {gaps.length > 0 ? (
        <TableCard title={<><Wrench size={14} /> Fakes, Stubs &amp; Harvesters to Build / Extend</>} label="Fakes, Stubs & Harvesters to Build / Extend"
          count={gaps.length} action={onOpenBrief ? <Button type="button" variant="secondary" size="sm" onClick={() => onOpenBrief("scaffold_gaps")}>Copy Build / HAR / Search Brief</Button> : null}
          headers={["Component & Fidelity", "Resolution & Method", "Interception / Missing Methods", "Gaps, Wiring & Candidate Quality"]}>
          {gaps.map((item, index) => {
            const [resLabel, resTone] = resolutionChip(item.resolution);
            return (
            <tr key={`${item.node_id}:${index}`}>
              <td className="px-3 py-2.5"><NodeIdentity item={item} onFocusNode={onFocusNode} /><FidelityChip item={item} onSetFidelity={canFidelity ? handleFidelity : undefined} disabled={locked} /></td>
              <td className="px-3 py-2.5">
                <Chip tone={resTone}>{resLabel}</Chip>
                {item.method ? <div className="mt-1"><Chip tone="neutral" className="font-mono">{item.method}</Chip></div> : null}
                {item.match_name ? <div className="mt-1 text-[11px] text-muted">Base: <code className="font-mono">{item.match_name}</code></div> : null}
              </td>
              <td className="px-3 py-2.5">
                {item.intercept_mode ? <Chip tone="neutral" className="font-mono">{item.intercept_mode}</Chip> : null}
                {item.hardcoded_host ? <div className="mt-1 font-mono text-[11.5px] text-text">Host: <strong>{item.hardcoded_host}</strong></div> : null}
                {item.missing_methods.length > 0 ? <div className="mt-1.5 flex flex-wrap gap-1">{item.missing_methods.map((m, i) => <Chip key={`${m}:${i}`} tone="warn" className="font-mono">{m}</Chip>)}</div> : null}
              </td>
              <td className="px-3 py-2.5"><HumanNotesCallout notes={item.human_notes} /><ItemNotes item={item} showGaps /><CandidateCompare item={item} onSelectCandidate={canOverride ? handleOverride : undefined} disabled={locked} /></td>
            </tr>
            );
          })}
        </TableCard>
      ) : null}

      {collectors.length > 0 ? (
        <TableCard title={<><HardDriveDownload size={14} /> Ready State Collection Harvesters</>} label="Ready State Collection Harvesters"
          count={collectors.length} action={onOpenSeeds ? <Button type="button" variant="default" size="sm" onClick={onOpenSeeds}>Open State Collection &amp; Seeds <ArrowRight size={12} /></Button> : null}
          headers={["Harvester", "Fidelity", "Detected Script / Engine", "State Pack Wiring"]}>
          {collectors.map((item, index) => (
            <tr key={`${item.node_id}:${index}`}>
              <td className="px-3 py-2.5"><NodeIdentity item={item} /></td>
              <td className="px-3 py-2.5"><FidelityChip item={item} onSetFidelity={canFidelity ? handleFidelity : undefined} disabled={locked} /></td>
              <td className="px-3 py-2.5 font-mono text-[11.5px] text-text">{item.match_name || "state-packs"}</td>
              <td className="px-3 py-2.5"><ItemNotes item={item} showGaps={false} /></td>
            </tr>
          ))}
        </TableCard>
      ) : null}

      <TableCard title="Reused Local Emulators & Gym Components" label="Reused Local Emulators & Gym Components" count={reused.length}
        headers={["Component", "Resolution", "Library Match", "Wiring & Candidate Notes"]}>
        {reused.map((item, index) => {
          const [resLabel, resTone] = resolutionChip(item.resolution);
          return (
          <tr key={`${item.node_id}:${index}`}>
            <td className="px-3 py-2.5"><NodeIdentity item={item} /><FidelityChip item={item} onSetFidelity={canFidelity ? handleFidelity : undefined} disabled={locked} /></td>
            <td className="px-3 py-2.5"><Chip tone={resTone}>{resLabel}</Chip></td>
            <td className="px-3 py-2.5 font-mono text-[11.5px] text-text">{item.match_name || "-"}{item.match_path ? <div className="mt-0.5 break-all text-[11px] text-muted">{item.match_path}</div> : null}</td>
            <td className="px-3 py-2.5"><HumanNotesCallout notes={item.human_notes} /><ItemNotes item={item} showGaps={false} /><CandidateCompare item={item} onSelectCandidate={canOverride ? handleOverride : undefined} disabled={locked} /></td>
          </tr>
          );
        })}
      </TableCard>

      <TableCard title="Real / Ephemeral Containers & Runtime Boundaries" label="Real / Ephemeral Containers & Runtime Boundaries" count={containers.length}
        headers={["Component & Fidelity", "Resolution", "Image / Boundary", "Notes"]}>
        {containers.map((item, index) => {
          const [resLabel, resTone] = resolutionChip(item.resolution);
          const hasNotes = item.wiring_notes.length > 0 || item.conflict_notes.length > 0;
          return (
          <tr key={`${item.node_id}:${index}`}>
            <td className="px-3 py-2.5"><NodeIdentity item={item} /><FidelityChip item={item} onSetFidelity={canFidelity ? handleFidelity : undefined} disabled={locked} /></td>
            <td className="px-3 py-2.5"><Chip tone={resTone}>{resLabel}</Chip></td>
            <td className="px-3 py-2.5 font-mono text-[11.5px] text-text">{item.match_name || "-"}</td>
            <td className="px-3 py-2.5 text-[12px] text-muted">{hasNotes ? <ItemNotes item={item} showGaps={false} /> : item.summary}</td>
          </tr>
          );
        })}
      </TableCard>

      {other.length > 0 ? (
        <TableCard title="Other Resolved Components" label="Other Resolved Components" count={other.length}
          headers={["Component & Fidelity", "Resolution", "Library Match", "Notes"]}>
          {other.map((item, index) => {
            const [resLabel, resTone] = resolutionChip(item.resolution);
            const hasNotes = item.wiring_notes.length > 0 || item.conflict_notes.length > 0;
            const summaryNode = item.summary ? <span className="text-[12px] text-muted">{item.summary}</span> : null;
            const notesNode = hasNotes ? <ItemNotes item={item} showGaps={false} /> : summaryNode;
            return (
              <tr key={`${item.node_id}:${index}`}>
                <td className="px-3 py-2.5"><NodeIdentity item={item} onFocusNode={onFocusNode} /><FidelityChip item={item} onSetFidelity={canFidelity ? handleFidelity : undefined} disabled={locked} /></td>
                <td className="px-3 py-2.5"><Chip tone={resTone}>{resLabel}</Chip></td>
                <td className="px-3 py-2.5 font-mono text-[11.5px] text-text">{item.match_name || "-"}{item.match_path ? <div className="mt-0.5 break-all text-[11px] text-muted">{item.match_path}</div> : null}</td>
                <td className="px-3 py-2.5"><HumanNotesCallout notes={item.human_notes} />{notesNode}<CandidateCompare item={item} onSelectCandidate={canOverride ? handleOverride : undefined} disabled={locked} /></td>
              </tr>
            );
          })}
        </TableCard>
      ) : null}

      {conversion.excluded_items.length > 0 ? (
        <section aria-label="Excluded components" className="grid min-w-0 gap-2">
          <h3 className="text-[11px] font-semibold uppercase tracking-[0.07em] text-faint">Excluded components</h3>
          <ul className="divide-y divide-border-soft rounded-xl border border-border-soft bg-panel">
            {conversion.excluded_items.map((item, index) => (
              <li key={`${item.node_id}:${index}`} className="flex min-w-0 flex-wrap items-center justify-between gap-2 px-4 py-3">
                <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                  <span className="min-w-0 break-words text-[13px] font-medium text-text">{item.label}</span>
                  {item.node_id !== item.label ? <span className="font-mono text-[11px] text-faint">{item.node_id}</span> : null}
                  {item.kind ? <Chip tone="neutral">{item.kind}</Chip> : null}
                  {item.scope_track ? <Chip tone="neutral">{item.scope_track}</Chip> : null}
                </div>
                {item.scope_reason ? <span className="min-w-0 break-words text-[12px] text-muted">{item.scope_reason}</span> : null}
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </section>
  );
}

"use client";

import { useState } from "react";

import { Chip, type ChipProps } from "@/components/ui/chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import { Failure } from "@/components/workflow-refinement";
import type { EvalPlan } from "@/data/eval-planner-client";
import { cn } from "@/lib/utils";

/** Props injected by the parent Eval Planner shell. */
export interface EvalPlannerConversionProps {
  plan: EvalPlan;
  onRecompute?: () => void;
  busy?: boolean;
  /** Hold the recompute while another change to the draft is pending or unapplied. */
  held?: boolean;
  onOpenBrief?: () => void;
}

type FilterKey = "all" | "gaps" | "matched";
type Tone = ChipProps["tone"];
type HumanNote = { note_id: string; note_kind: string; label: string; text: string; edge_label: string };
type Candidate = { id: string; name: string; tier: string; path: string };
type ExcludedItem = { node_id: string; label: string; kind: string; scope_track: string; scope_reason: string };
type ConversionItem = {
  node_id: string; label: string; kind: string; provider: string; fidelity: string; resolution: string;
  match_source: string; match_name: string; match_path: string; method: string; intercept_mode: string;
  hardcoded_host: string; missing_methods: string[]; gaps: string[]; wiring_notes: string[];
  prompt_notes: string[]; conflict_notes: string[]; human_notes: HumanNote[]; summary: string;
  needs_agent_action: boolean; candidates: Candidate[];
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
  ["extended", ["extended", "accent"]],
  ["simplified", ["simplified", "neutral"]],
  ["off", ["off", "neutral"]],
]);
const NOTE_KIND_LABELS = new Map<string, string>([
  ["replace_behavior", "Replace behavior"],
  ["expected_state", "Expected state"],
  ["state_grabber", "State grabber"],
  ["wiring", "Wiring"],
]);
const FILTERS: readonly (readonly [FilterKey, string])[] = [
  ["all", "All"], ["gaps", "Unresolved gaps"], ["matched", "Matched"],
];

/** Accept non-null objects other than arrays. */
function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

/** Return a trimmed string or empty string. */
function asText(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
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

/** Return pill button classes matching EvalPlannerCatalog. */
function pillClass(active: boolean): string {
  return cn(
    "inline-flex min-w-0 items-baseline gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11.5px]",
    active
      ? "border-accent bg-accent-dim text-accent"
      : "border-border bg-panel text-muted hover:border-accent/50 hover:text-text",
  );
}

/** Keep attached notes with a label or text. */
function parseHumanNote(row: unknown): HumanNote | null {
  if (!isRecord(row)) return null;
  const label = asText(row.label);
  const text = asText(row.text);
  if (!label && !text) return null;
  return {
    note_id: asText(row.note_id), note_kind: asText(row.note_kind),
    label, text, edge_label: asText(row.edge_label),
  };
}

/** Keep ranked candidates with an ID or name. */
function parseCandidate(row: unknown): Candidate | null {
  if (!isRecord(row)) return null;
  const id = asText(row.id);
  const name = asText(row.name);
  if (!id && !name) return null;
  return { id, name, tier: asText(row.tier), path: asText(row.path) };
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
    node_id: nodeId || label,
    label: label || nodeId,
    kind: asText(row.kind), provider: asText(row.provider),
    fidelity: asText(row.fidelity) || "extended", resolution: asText(row.resolution),
    match_source: asText(row.match_source), match_name: asText(row.match_name), match_path: asText(row.match_path),
    method: asText(row.method), intercept_mode: asText(row.intercept_mode), hardcoded_host: asText(row.hardcoded_host),
    missing_methods: methods.items, gaps: gaps.items,
    wiring_notes: parseList(row.wiring_notes, asText).items,
    prompt_notes: parseList(row.prompt_notes, asText).items,
    conflict_notes: parseList(row.conflict_notes, asText).items,
    human_notes: parseList(row.human_notes, parseHumanNote).items,
    summary: asText(row.summary),
    needs_agent_action: action ?? hasGap,
    candidates: parseList(row.candidates, parseCandidate).items,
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

/** Count accepted components for the summary and invalid top-level lists or rows for the alert. */
function parseConversion(raw: unknown) {
  if (!isRecord(raw)) return null;
  const parsedItems = parseList(raw.items, parseItem);
  const parsedExcluded = parseList(raw.excluded_items, parseExcluded);
  const counts = new Map<string, number>();
  const fidelityCounts = new Map<string, number>();
  let collectors = 0;
  for (const { resolution, fidelity, kind } of parsedItems.items) {
    counts.set(resolution, (counts.get(resolution) ?? 0) + 1);
    fidelityCounts.set(fidelity, (fidelityCounts.get(fidelity) ?? 0) + 1);
    if (kind === "state_collector") collectors++;
  }
  const detail = Array.from(fidelityCounts, ([key, count]) => `${count} ${key}`);
  if (collectors) detail.push(`${collectors} ${collectors === 1 ? "collector" : "collectors"}`);
  return {
    generated_at: asText(raw.generated_at),
    counts,
    inScopeDetail: detail.join(" · "),
    items: parsedItems.items,
    excluded_items: parsedExcluded.items,
    dropped_count: parsedItems.dropped + parsedExcluded.dropped,
  };
}

/** Render the standalone Convert & Gaps view. The Planner shell owns mounting and actions. */
export function EvalPlannerConversion({
  plan, onRecompute, busy = false, held = false, onOpenBrief,
}: EvalPlannerConversionProps) {
  const [filter, setFilter] = useState<FilterKey>("all");
  const conversion = parseConversion(plan.conversion);
  const header = (
    <header className="flex min-w-0 flex-wrap items-start justify-between gap-2">
      <div className="grid min-w-0 gap-0.5">
        <div className="flex min-w-0 flex-wrap items-baseline gap-2">
          <h2 className="min-w-0 break-words text-[15px] font-semibold text-text">{plan.name}</h2>
          <span className="font-mono text-[11px] text-faint">{plan.id}</span>
        </div>
        {conversion?.generated_at ? (
          <span className="font-mono text-[11px] tabular-nums text-faint">{conversion.generated_at}</span>
        ) : null}
      </div>
      {onRecompute || onOpenBrief ? (
        <div className="flex flex-wrap items-center gap-2">
          {onOpenBrief ? <button type="button" className="button-secondary" onClick={onOpenBrief}>Open brief</button> : null}
          {onRecompute ? (
            <button type="button" className={conversion || held ? "button-secondary" : "button-primary"} disabled={busy || held} onClick={onRecompute}>
              {busy ? "Recomputing…" : "Recompute conversion"}
            </button>
          ) : null}
        </div>
      ) : null}
    </header>
  );

  if (!conversion) {
    return (
      <section aria-label="Eval Planner conversion" className="grid min-w-0 gap-3">
        {header}
        <p className="rounded-xl border border-border-soft bg-panel p-4 font-mono text-[12px] text-faint">
          No conversion computed yet.
        </p>
      </section>
    );
  }

  const gapItems = conversion.items.filter((item) => item.needs_agent_action);
  const matchedItems = conversion.items.filter((item) => !item.needs_agent_action);
  const rows = { all: conversion.items, gaps: gapItems, matched: matchedItems };
  const visibleItems = rows[filter];
  const emptyText = conversion.items.length === 0 && filter === "all"
    ? "No in-scope components."
    : "No components match this filter.";

  return (
    <section aria-label="Eval Planner conversion" className="grid min-w-0 gap-4">
      {header}
      {conversion.dropped_count > 0 ? (
        <Failure text={`${conversion.dropped_count} conversion ${conversion.dropped_count === 1 ? "entry" : "entries"} could not be displayed.`} />
      ) : null}
      <section aria-label="Conversion summary">
        <TileGrid>
          <SummaryTile label="In scope" value={conversion.items.length} detail={conversion.inScopeDetail} />
          <SummaryTile label="Unresolved gaps" value={gapItems.length} tone={gapItems.length > 0 ? "text-err" : "text-ok"} />
          <SummaryTile label="Matched" value={matchedItems.length} tone="text-ok" />
          <SummaryTile label="Excluded" value={conversion.excluded_items.length} tone="text-muted" />
          {conversion.counts.size > 0 ? (
            <Tile className="gap-2 p-4">
              <span className="text-[11px] font-semibold uppercase tracking-[0.07em] text-faint">Resolution tiers</span>
              <div className="flex flex-wrap gap-1.5">
                {[...conversion.counts].map(([key, count]) => {
                  const [label, tone] = resolutionChip(key);
                  return <Chip key={key} tone={tone} className="font-mono tabular-nums">{`${label} ${count}`}</Chip>;
                })}
              </div>
            </Tile>
          ) : null}
        </TileGrid>
      </section>
      <div role="group" aria-label="Filter components" className="flex min-w-0 flex-wrap gap-1.5">
        {FILTERS.map(([key, label]) => {
          const active = filter === key;
          return (
            <button key={key} type="button" aria-pressed={active} className={pillClass(active)} onClick={() => setFilter(key)}>
              <span className="font-medium">{label}</span>{" "}
              <span className="font-mono text-[10.5px] tabular-nums text-faint">{rows[key].length}</span>
            </button>
          );
        })}
      </div>
      {visibleItems.length > 0 ? (
        <ul aria-label="Conversion components" className="divide-y divide-border-soft rounded-xl border border-border-soft bg-panel">
          {visibleItems.map((item, index) => <ConversionRow key={`${item.node_id}:${index}`} item={item} />)}
        </ul>
      ) : (
        <p className="rounded-xl border border-border-soft bg-panel p-4 font-mono text-[12px] text-faint">{emptyText}</p>
      )}
      {filter === "all" && conversion.excluded_items.length > 0 ? (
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

/** Render one summary metric tile inside `TileGrid`. */
function SummaryTile({ label, value, tone = "text-text", detail = "" }: {
  label: string; value: number; tone?: string; detail?: string;
}) {
  return (
    <Tile className="gap-1 p-4">
      <span className="text-[11px] font-semibold uppercase tracking-[0.07em] text-faint">{label}</span>
      <span className={cn("font-mono text-[24px] font-medium tabular-nums", tone)}>{value}</span>
      {detail ? <span className="font-mono text-[11px] tabular-nums text-muted">{detail}</span> : null}
    </Tile>
  );
}

/** Render one in-scope conversion item row inside the divided component list. */
function ConversionRow({ item }: { item: ConversionItem }) {
  const [resLabel, resTone] = resolutionChip(item.resolution);
  const [fidLabel, fidTone] = FIDELITY_META.get(item.fidelity) ?? [item.fidelity, "neutral"];
  const method = item.method && item.method !== "none" ? item.method : "";
  const intercept = item.intercept_mode && item.intercept_mode !== "none" ? item.intercept_mode : "";
  const hasMeta = Boolean(
    item.match_name || item.match_source || item.match_path || method || intercept || item.hardcoded_host || item.kind || item.provider,
  );
  return (
    <li className="grid min-w-0 gap-2.5 p-4">
      <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
        <div className="grid min-w-0 gap-0.5">
          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
            <span className="min-w-0 break-words text-[13.5px] font-semibold text-text">{item.label}</span>
            {item.node_id !== item.label ? <span className="font-mono text-[11px] text-faint">{item.node_id}</span> : null}
          </div>
          {item.summary ? <p className="min-w-0 break-words text-[12px] text-muted">{item.summary}</p> : null}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <Chip tone={resTone}>{resLabel}</Chip>
          <Chip tone={fidTone}>{fidLabel}</Chip>
          {item.needs_agent_action ? <Chip tone="err">Action needed</Chip> : null}
        </div>
      </div>
      {hasMeta ? (
        <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 font-mono text-[11px] text-muted">
          {item.match_name ? <span className="break-all text-text">{item.match_name}</span> : null}
          {item.match_source ? <span>{item.match_source}</span> : null}
          {item.match_path ? <span className="break-all text-faint">{item.match_path}</span> : null}
          {method ? <span>{method}</span> : null}
          {intercept ? <span>{intercept}</span> : null}
          {item.hardcoded_host ? <span className="text-warn">{item.hardcoded_host}</span> : null}
          {item.kind ? <span className="text-faint">{item.kind}</span> : null}
          {item.provider ? <span className="text-faint">{item.provider}</span> : null}
        </div>
      ) : null}
      {item.missing_methods.length > 0 ? (
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <span className="text-[11px] font-semibold text-warn">Missing methods:</span>
          {item.missing_methods.map((m, i) => <Chip key={`${m}:${i}`} tone="warn" className="font-mono">{m}</Chip>)}
        </div>
      ) : null}
      <NoticeList title="Gaps" items={item.gaps} className="border-err/40 bg-err-dim text-err" />
      <NoticeList title="Conflicts" items={item.conflict_notes} className="border-warn/40 bg-warn-dim text-warn" />
      <NoticeList title="Wiring notes" items={item.wiring_notes} className="border-border-soft bg-elev text-muted" />
      <NoticeList title="Prompt notes" items={item.prompt_notes} className="border-border bg-elev2 text-text" />
      {item.human_notes.length > 0 ? (
        <div className="grid min-w-0 gap-1.5">
          {item.human_notes.map((note, index) => {
            const kindLabel = NOTE_KIND_LABELS.get(note.note_kind) ?? note.note_kind;
            return (
              <div key={`${note.note_id || note.label}:${index}`} className="grid min-w-0 gap-0.5 rounded-lg border border-border-soft bg-elev px-3 py-2 text-[12px] text-text">
                <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                  {kindLabel ? <Chip tone="neutral">{kindLabel}</Chip> : null}
                  {note.label ? <span className="font-medium text-text">{note.label}</span> : null}
                  {note.edge_label ? <span className="font-mono text-[10.5px] text-faint">{note.edge_label}</span> : null}
                </div>
                {note.text ? <p className="min-w-0 break-words text-muted">{note.text}</p> : null}
              </div>
            );
          })}
        </div>
      ) : null}
      {item.candidates.length > 0 ? (
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <span className="text-[11px] font-semibold text-faint">Candidates:</span>
          {item.candidates.map((cand, index) => {
            const display = cand.name || cand.id;
            return (
              <Chip key={`${cand.id || cand.name}:${index}`} tone="neutral" className="font-mono">
                {cand.tier ? `${display} (${cand.tier})` : display}
              </Chip>
            );
          })}
        </div>
      ) : null}
    </li>
  );
}

/** Show the notice title and lines together when there are entries. */
function NoticeList({ title, items, className }: { title: string; items: readonly string[]; className: string }) {
  if (items.length === 0) return null;
  return (
    <div className={cn("grid min-w-0 gap-1 rounded-lg border px-3 py-2 text-[12px]", className)}>
      <span className="text-[10.5px] font-semibold uppercase tracking-[0.06em]">{title}</span>
      {items.map((text, index) => <p key={`${title}:${index}`} className="min-w-0 break-words">{text}</p>)}
    </div>
  );
}

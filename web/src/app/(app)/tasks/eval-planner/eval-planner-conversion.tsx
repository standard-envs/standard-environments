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
  needs_agent_action: boolean | null; candidates: Candidate[];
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

/** Narrow unknown values to plain non-array objects. */
function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

/** Reject keys colliding with Object.prototype properties. */
function isPrototypeKey(key: string): boolean {
  return Object.hasOwn(Object.prototype, key);
}

/** Return a trimmed string or empty string. */
function asText(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

/** Keep non-empty strings from an unknown array. */
function asStringList(value: unknown): string[] {
  return Array.isArray(value) ? value.map(asText).filter(Boolean) : [];
}

/** Keep nonnegative integer counts. */
function asCount(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : null;
}

/** Parse a count record into a safe Map, ignoring prototype keys. */
function asCountMap(value: unknown): Map<string, number> {
  const map = new Map<string, number>();
  if (!isRecord(value)) return map;
  for (const [key, raw] of Object.entries(value)) {
    const count = asCount(raw);
    if (!isPrototypeKey(key) && count !== null) map.set(key, count);
  }
  return map;
}

/** Parse an unknown array through a row parser, dropping invalid rows. */
function parseList<T>(raw: unknown, parse: (row: unknown) => T | null): { items: T[]; dropped: number } {
  if (!Array.isArray(raw)) return { items: [], dropped: 0 };
  const items = raw.flatMap((row) => {
    const parsed = parse(row);
    return parsed ? [parsed] : [];
  });
  return { items, dropped: raw.length - items.length };
}

/** Match converter.py: honor boolean `needs_agent_action`, else inspect gaps/missing_methods. */
function isGap(item: ConversionItem): boolean {
  if (item.needs_agent_action !== null) return item.needs_agent_action;
  return item.gaps.length > 0 || item.missing_methods.length > 0;
}

/** Map a resolution key to its display label and Chip tone. */
function resolutionChip(key: string): readonly [string, Tone] {
  return RESOLUTION_META.get(key) ?? [key || "Unknown", "neutral"];
}

/** Format non-zero fidelity counts for the In scope tile. */
function fidelityLine(counts: ReadonlyMap<string, number>): string {
  return ["extended", "simplified", "off"]
    .flatMap((k) => {
      const n = counts.get(k);
      return n ? [`${n} ${k}`] : [];
    })
    .join(" · ");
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

/** Parse one attached human note object, returning null when empty or malformed. */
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

/** Parse one ranked catalog candidate, returning null without id or name. */
function parseCandidate(row: unknown): Candidate | null {
  if (!isRecord(row)) return null;
  const id = asText(row.id);
  const name = asText(row.name);
  if (!id && !name) return null;
  return { id, name, tier: asText(row.tier), path: asText(row.path) };
}

/** Parse one conversion item matching T2S `converter.py` `_match_node()`. */
function parseItem(row: unknown): ConversionItem | null {
  if (!isRecord(row)) return null;
  const nodeId = asText(row.node_id);
  const label = asText(row.label);
  return {
    node_id: nodeId || label || "unknown-node",
    label: label || nodeId || "Unknown component",
    kind: asText(row.kind), provider: asText(row.provider),
    fidelity: asText(row.fidelity), resolution: asText(row.resolution),
    match_source: asText(row.match_source), match_name: asText(row.match_name), match_path: asText(row.match_path),
    method: asText(row.method), intercept_mode: asText(row.intercept_mode), hardcoded_host: asText(row.hardcoded_host),
    missing_methods: asStringList(row.missing_methods), gaps: asStringList(row.gaps),
    wiring_notes: asStringList(row.wiring_notes), prompt_notes: asStringList(row.prompt_notes),
    conflict_notes: asStringList(row.conflict_notes),
    human_notes: parseList(row.human_notes, parseHumanNote).items,
    summary: asText(row.summary),
    needs_agent_action: typeof row.needs_agent_action === "boolean" ? row.needs_agent_action : null,
    candidates: parseList(row.candidates, parseCandidate).items,
  };
}

/** Parse one out-of-scope row from `conversion.excluded_items`. */
function parseExcluded(row: unknown): ExcludedItem | null {
  if (!isRecord(row)) return null;
  const nodeId = asText(row.node_id);
  const label = asText(row.label);
  return {
    node_id: nodeId || label || "unknown-node", label: label || nodeId || "Unknown component",
    kind: asText(row.kind), scope_track: asText(row.scope_track), scope_reason: asText(row.scope_reason),
  };
}

/** Parse `plan.conversion` defensively and derive missing counts from valid rows. */
function parseConversion(raw: unknown) {
  if (!isRecord(raw)) return null;
  const parsedItems = parseList(raw.items, parseItem);
  const parsedExcluded = parseList(raw.excluded_items, parseExcluded);
  const counts = asCountMap(raw.counts);
  if (counts.size === 0) {
    for (const item of parsedItems.items) {
      if (item.resolution && !isPrototypeKey(item.resolution)) {
        counts.set(item.resolution, (counts.get(item.resolution) ?? 0) + 1);
      }
    }
  }
  return {
    generated_at: asText(raw.generated_at),
    counts,
    fidelity_counts: asCountMap(raw.fidelity_counts),
    collector_count: asCount(raw.collector_count),
    gap_count: asCount(raw.gap_count) ?? parsedItems.items.filter(isGap).length,
    in_scope_count: asCount(raw.in_scope_count) ?? parsedItems.items.length,
    excluded_count: asCount(raw.excluded_count) ?? parsedExcluded.items.length,
    items: parsedItems.items,
    excluded_items: parsedExcluded.items,
    dropped_count: parsedItems.dropped + parsedExcluded.dropped,
  };
}

/** Render a standalone, read-only Convert & Gaps view for an `EvalPlan`. */
export function EvalPlannerConversion({
  plan, onRecompute, busy = false, onOpenBrief,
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
            <button type="button" className={conversion ? "button-secondary" : "button-primary"} disabled={busy} onClick={onRecompute}>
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

  const gapItems = conversion.items.filter(isGap);
  const matchedItems = conversion.items.filter((item) => !isGap(item));
  const filterCounts = new Map<FilterKey, number>([
    ["all", conversion.items.length], ["gaps", gapItems.length], ["matched", matchedItems.length],
  ]);
  let visibleItems: readonly ConversionItem[] = conversion.items;
  if (filter === "gaps") visibleItems = gapItems;
  else if (filter === "matched") visibleItems = matchedItems;
  const tierEntries = [...conversion.counts.entries()].filter(([, count]) => count > 0);
  const fidelityText = fidelityLine(conversion.fidelity_counts);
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
          <SummaryTile label="In scope" value={conversion.in_scope_count} detail={fidelityText} />
          <SummaryTile label="Unresolved gaps" value={conversion.gap_count} tone={conversion.gap_count > 0 ? "text-err" : "text-ok"} />
          <SummaryTile label="Matched" value={matchedItems.length} tone="text-ok" />
          <SummaryTile
            label="Excluded"
            value={conversion.excluded_count}
            tone="text-muted"
            detail={conversion.collector_count === null ? "" : `${conversion.collector_count} ${conversion.collector_count === 1 ? "collector" : "collectors"}`}
          />
          {tierEntries.length > 0 ? (
            <Tile className="gap-2 p-4">
              <span className="text-[11px] font-semibold uppercase tracking-[0.07em] text-faint">Resolution tiers</span>
              <div className="flex flex-wrap gap-1.5">
                {tierEntries.map(([key, count]) => {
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
              <span className="font-medium">{label}</span>
              <span className="font-mono text-[10.5px] tabular-nums text-faint">{filterCounts.get(key) ?? 0}</span>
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
  const fidEntry = item.fidelity ? (FIDELITY_META.get(item.fidelity) ?? ([item.fidelity, "neutral"] as const)) : null;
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
          {fidEntry ? <Chip tone={fidEntry[1]}>{fidEntry[0]}</Chip> : null}
          {isGap(item) ? <Chip tone="err">Action needed</Chip> : null}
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

/** Render a titled block of grounded notice lines when non-empty. */
function NoticeList({ title, items, className }: { title: string; items: readonly string[]; className: string }) {
  if (items.length === 0) return null;
  return (
    <div className={cn("grid min-w-0 gap-1 rounded-lg border px-3 py-2 text-[12px]", className)}>
      <span className="text-[10.5px] font-semibold uppercase tracking-[0.06em]">{title}</span>
      {items.map((text, index) => <p key={`${title}:${index}`} className="min-w-0 break-words">{text}</p>)}
    </div>
  );
}

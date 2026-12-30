"use client";

import { useId, useRef, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { fitsSeatFilterBytes, MAX_SEAT_FILTERS, normalizeSeatPredicates, type Workflows } from "@/data/leaderboard-filters";
import { byCodePoint } from "@/lib/by-code-point";
import { extractWorkflowFacets, LEADERBOARD_GROUP_FIELDS, type CompetitorRow, type FacetFilters, type SeatPredicate } from "@/lib/leaderboard-facets";
import type { useWorkflowScope } from "@/lib/workflow-scope-url";

const SEAT_FIELDS = { seat: "Seat", role: "Role", model: "Model", reasoning: "Reasoning", harness: "Harness" } as const;
const KINDS = [["all", "All"], ["single", "Single"], ["team", "Teams"], ["unresolved", "Unresolved"]] as const;

/** Resolve the selectable and applied grouping from the same workflow capabilities. */
export function workflowGrouping(workflows: Workflows | undefined, groupBy: string) {
  let fields: ReadonlyArray<readonly [string, string]> = [];
  if (workflows?.modes.includes("team")) {
    fields = [...LEADERBOARD_GROUP_FIELDS, ...workflows.label_keys.map((key) => [`label:${key}`, `Label: ${key}`] as const)];
  } else if (workflows?.modes.includes("multi_step") || workflows?.counts.unresolved) {
    fields = LEADERBOARD_GROUP_FIELDS.filter(([value]) => value === "score_bucket");
  }
  return { fields, value: fields.some(([value]) => value === groupBy) ? groupBy : "" };
}

/** Combine declared workflow capabilities with the page's observed facets and counts. */
export function mergeWorkflows(page?: Workflows, declared?: Workflows): Workflows {
  if (!page || !declared) return page ?? declared;
  const modes = new Set([...page.modes, ...declared.modes]);
  if (modes.has("team") && modes.has("single")) modes.add("mixed");
  return { modes: [...modes], counts: page.counts, roles: unique(page.roles, declared.roles),
    label_keys: unique(page.label_keys, declared.label_keys), steps: unique(page.steps, declared.steps) };
}

/** Distinct ordered choices from all authorized sources. */
function unique(...lists: string[][]) { return [...new Set(lists.flat())].sort(byCodePoint); }

/** Give a free-text input any values already seen on this page or in the owner summary. */
function SuggestionInput({ label, name, choices, values }: { label: string; name: string; choices: string[]; values?: string[] }) {
  const list = useId();
  // New predicates start with one value per field. Shared predicates keep their supplied alternatives.
  return <div className="grid gap-1">
    {(values?.length ? values : [""]).map((value, index) => <label key={index} className="grid gap-1">
      {index ? `${label} alternative ${index}` : label}
      <input className="input min-w-0" name={name} defaultValue={value} list={choices.length ? list : undefined} />
    </label>)}
    {choices.length > 0 && <datalist id={list}>{choices.map((choice) => <option key={choice} value={choice} />)}</datalist>}
  </div>;
}

/** Gather all of one fieldset's values into one predicate. */
function readPredicate(data: FormData, index: number, keys: string[]): SeatPredicate {
  /** Read each of this field's allowed values. */
  const allowed = (field: string) => data.getAll(`${index}:${field}`).map((value) => String(value).trim()).filter(Boolean);
  const fields = Object.entries(SEAT_FIELDS).flatMap(([field]) => {
    const values = allowed(field);
    return values.length ? [[field, values]] : [];
  });
  const labels = keys.flatMap((key) => {
    const values = allowed(`label:${key}`);
    return values.length ? [[key, values]] : [];
  });
  return Object.fromEntries(labels.length ? [...fields, ["labels", Object.fromEntries(labels)]] : fields);
}

/** Edit same-seat predicates and score bounds together. */
function FilterForm({ filters, rows, workflows, team, apply }: {
  filters?: FacetFilters; rows: CompetitorRow[]; workflows: Workflows; team: boolean; apply: (filters: FacetFilters) => void;
}) {
  const held = filters?.seat_filters ?? [];
  const [indices, setIndices] = useState(() => Array.from({ length: Math.max(1, held.length) }, (_, index) => index));
  const nextIndex = useRef(indices.length);
  const [error, setError] = useState("");
  const observed = extractWorkflowFacets(rows);
  const keys = unique(workflows?.label_keys ?? [], Object.keys(observed.labels), ...held.map((item) => Object.keys(item.labels ?? {})));
  const choices = { seat: unique(rows.flatMap((row) => row.team?.seats.map((seat) => seat.name) ?? [])),
    role: unique(workflows?.roles ?? [], observed.roles), model: observed.models, reasoning: observed.reasoning, harness: observed.harnesses };

  /** Keep each fieldset's input values stable when another predicate is removed. */
  function addPredicate() {
    const index = nextIndex.current++;
    setIndices((current) => [...current, index]);
  }

  /** Commit the draft after validating that the two score bounds are ordered. */
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const min = data.get("min_score"), max = data.get("max_score");
    const min_score = min ? Number(min) : undefined, max_score = max ? Number(max) : undefined;
    if (min_score !== undefined && max_score !== undefined && min_score > max_score) {
      setError("Minimum score must be at most the maximum score.");
      return;
    }
    const seat_filters = team ? indices.map((index) => readPredicate(data, index, keys)).filter((item) => Object.keys(item).length) : filters?.seat_filters;
    if (seat_filters?.length && (!fitsSeatFilterBytes(JSON.stringify(seat_filters)) || !normalizeSeatPredicates(seat_filters))) {
      setError("Reduce the number or length of seat filter values and try again.");
      return;
    }
    setError("");
    apply({ ...filters, seat_filters, min_score, max_score, include_unscored: data.has("include_unscored") || undefined });
  }

  return <form onSubmit={submit} className="space-y-2">
    {team && indices.map((index, position) => <fieldset key={index} className="grid grid-cols-[repeat(auto-fit,minmax(9rem,1fr))] items-end gap-2">
      <legend className="mb-1 text-muted">{["Seat filter", "Second seat filter"][position] ?? `Seat filter ${position + 1}`}</legend>
      {(Object.keys(SEAT_FIELDS) as (keyof typeof SEAT_FIELDS)[]).map((field) => <SuggestionInput key={field}
        label={SEAT_FIELDS[field]} name={`${index}:${field}`} choices={choices[field]} values={held[index]?.[field]} />)}
      {keys.map((key) => <SuggestionInput key={key} label={`Label: ${key}`} name={`${index}:label:${key}`}
        choices={Object.hasOwn(observed.labels, key) ? observed.labels[key] : []} values={held[index]?.labels?.[key]} />)}
      {indices.length > 1 && <Button size="sm" type="button" aria-label={`Remove seat filter ${position + 1}`}
        onClick={() => setIndices((current) => current.filter((value) => value !== index))}>Remove</Button>}
    </fieldset>)}
    <div className="flex flex-wrap items-end gap-2">
      {team && <Button size="sm" type="button" disabled={indices.length >= MAX_SEAT_FILTERS} onClick={addPredicate}>Add seat filter</Button>}
      <label className="grid gap-1">Minimum score<input className="input w-28" type="number" step="any" name="min_score" defaultValue={filters?.min_score} /></label>
      <label className="grid gap-1">Maximum score<input className="input w-28" type="number" step="any" name="max_score" defaultValue={filters?.max_score} /></label>
      <label className="flex items-center gap-2 py-1"><input type="checkbox" name="include_unscored" defaultChecked={filters?.include_unscored} />Include unscored</label>
      <Button variant="primary" size="sm" type="submit">Apply filters</Button>
    </div>
    {error && <p role="alert" className="text-warn">{error}</p>}
  </form>;
}

/** Present the workflow controls supported by this authorized owner and page. */
export function TeamFacetBar({ workflows, rows, scope }: { workflows?: Workflows; rows: CompetitorRow[]; scope: ReturnType<typeof useWorkflowScope> }) {
  const team = workflows?.modes.includes("team") ?? false;
  const mixed = workflows?.modes.includes("mixed") ?? false;
  const multiStep = workflows?.modes.includes("multi_step") ?? false;
  const steps = workflows?.steps ?? [];
  const counts = workflows?.counts ?? {};
  const selectedStep = scope.filters?.step ?? "";
  const unresolved = counts.unresolved ?? 0;
  const showSingle = mixed || (unresolved > 0 && (counts.single ?? 0) > 0);
  const { filters, groupBy, setScope } = scope;
  const urlFilters = { ...filters, step: scope.requestedStep };
  const { fields, value } = workflowGrouping(workflows, groupBy);
  const clear = (filters || scope.requestedStep) && <Button size="sm" type="button" onClick={() => setScope(undefined, groupBy)}>Clear filters</Button>;
  const clearGrouping = groupBy && !value && <Button size="sm" type="button" onClick={() => setScope(urlFilters)}>Clear grouping</Button>;
  const stepControl = (steps.length > 0 || selectedStep || scope.requestedStep) && <label className="flex items-center gap-2">Step
    <select aria-label="Step" className="input" value={selectedStep} onChange={(event) => setScope({ ...filters, step: event.target.value || undefined }, groupBy)}>
      <option value="">Overall</option>
      {selectedStep && !steps.includes(selectedStep) && <option value={selectedStep}>{selectedStep}</option>}
      {steps.map((step) => <option key={step}>{step}</option>)}
    </select>
  </label>;
  const detailed = !!workflows && fields.length > 0;
  if (!detailed && !filters && !groupBy && !stepControl) return null;
  const kinds = KINDS.filter(/** Offer each competitor kind when the benchmark supports it. */ ([kind]) =>
    kind === "all" || (kind === "unresolved" && unresolved > 0) || (kind === "single" && showSingle) || (kind === "team" && team));

  return <section aria-label="Workflow leaderboard" className="space-y-3 rounded border border-border-soft bg-panel p-3 text-sm">
    <div className="flex flex-wrap items-center gap-2">
      {detailed && team && !mixed && <Chip tone="ok">Team leaderboard</Chip>}
      {detailed && multiStep && <Chip tone="ok">Multi-step</Chip>}
      {detailed && (mixed || unresolved > 0) && <div role="group" aria-label="Competitor kind" className="flex flex-wrap gap-2">
        {kinds.map(([kind, label]) => <Button key={kind} type="button" size="sm"
          aria-pressed={(filters?.competitor_kind ?? "all") === kind}
          className="aria-pressed:border-accent aria-pressed:bg-accent-dim aria-pressed:text-accent"
          onClick={() => setScope({ ...urlFilters, competitor_kind: kind }, groupBy)}>
          {label} ({kind === "all" ? KINDS.slice(1).reduce((total, [kind]) => total + (counts[kind] ?? 0), 0) : counts[kind] ?? 0})
        </Button>)}
      </div>}
      {!detailed && filters && <span className="text-muted">Filters active</span>}
      {stepControl}
      {scope.requestedStep && !selectedStep && <Button size="sm" type="button" onClick={() => setScope(filters, groupBy)}>Clear step</Button>}
      {detailed && <label className="flex items-center gap-2">Group by
        <select aria-label="Group by" className="input" value={value} onChange={(event) => setScope(urlFilters, event.target.value)}>
          <option value="">None</option>{fields.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>}
      {!detailed && clear}
      {clearGrouping}
    </div>
    {detailed && <>
      <FilterForm key={JSON.stringify([filters?.seat_filters, filters?.min_score, filters?.max_score, filters?.include_unscored])}
        filters={urlFilters} rows={rows} workflows={workflows} team={team} apply={(next) => setScope(next, groupBy)} />
      {clear}
    </>}
  </section>;
}

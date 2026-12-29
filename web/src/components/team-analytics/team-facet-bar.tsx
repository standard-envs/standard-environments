"use client";

import { useId, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import type { Workflows } from "@/data/leaderboard-filters";
import { byCodePoint } from "@/lib/by-code-point";
import { extractWorkflowFacets, type CompetitorRow, type FacetFilters, type SeatPredicate } from "@/lib/leaderboard-facets";
import type { useWorkflowScope } from "@/lib/workflow-scope-url";

const GROUP_FIELDS = [["lineup", "Lineup"], ["role", "Role"], ["seat", "Seat"], ["model", "Model"],
  ["reasoning", "Reasoning"], ["harness", "Harness"], ["score_bucket", "Score band"]];
const SEAT_FIELDS = { seat: "Seat", role: "Role", model: "Model", reasoning: "Reasoning", harness: "Harness" } as const;
const KINDS = [["all", "All"], ["single", "Single"], ["team", "Teams"], ["unresolved", "Unresolved"]] as const;

/** Whether the page supports workflow controls alongside its existing leaderboard. */
export function showsWorkflows(workflows?: Workflows) {
  return workflows?.modes.some((mode) => mode === "team" || mode === "multi_step") || !!workflows?.counts.unresolved;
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
function SuggestionInput({ label, name, choices, value }: { label: string; name: string; choices: string[]; value?: string }) {
  const list = useId();
  return <label className="grid gap-1">{label}
    <input className="input min-w-0" name={name} defaultValue={value} list={choices.length ? list : undefined} />
    {choices.length > 0 && <datalist id={list}>{choices.map((choice) => <option key={choice} value={choice} />)}</datalist>}
  </label>;
}

/** Gather all of one fieldset's values into one predicate. */
function readPredicate(data: FormData, index: number, keys: string[]): SeatPredicate {
  const allowed = (field: string) => {
    const value = String(data.get(`${index}:${field}`) ?? "").trim();
    return value ? [value] : [];
  };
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

/** Edit one or two same-seat predicates and the score bounds together. */
function FilterForm({ filters, rows, workflows, team, apply }: {
  filters?: FacetFilters; rows: CompetitorRow[]; workflows: Workflows; team: boolean; apply: (filters: FacetFilters) => void;
}) {
  const held = filters?.seat_filters ?? [];
  const [second, setSecond] = useState(held.length > 1);
  const [rangeError, setRangeError] = useState(false);
  const observed = extractWorkflowFacets(rows);
  const keys = unique(workflows?.label_keys ?? [], Object.keys(observed.labels), ...held.map((item) => Object.keys(item.labels ?? {})));
  const choices = { seat: unique(rows.flatMap((row) => row.team?.seats.map((seat) => seat.name) ?? [])),
    role: unique(workflows?.roles ?? [], observed.roles), model: observed.models, reasoning: observed.reasoning, harness: observed.harnesses };

  /** Commit the draft after validating that the two score bounds are ordered. */
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const min = data.get("min_score"), max = data.get("max_score");
    const min_score = min ? Number(min) : undefined, max_score = max ? Number(max) : undefined;
    if (min_score !== undefined && max_score !== undefined && min_score > max_score) {
      setRangeError(true);
      return;
    }
    setRangeError(false);
    const seat_filters = team ? [0, ...(second ? [1] : [])].map((index) => readPredicate(data, index, keys)).filter((item) => Object.keys(item).length) : undefined;
    apply({ ...filters, seat_filters, min_score, max_score, include_unscored: data.has("include_unscored") || undefined });
  }

  return <form onSubmit={submit} className="space-y-2">
    {team && [0, ...(second ? [1] : [])].map((index) => <fieldset key={index} className="grid grid-cols-[repeat(auto-fit,minmax(9rem,1fr))] items-end gap-2">
      <legend className="mb-1 text-muted">{index === 0 ? "Seat filter" : "Second seat filter"}</legend>
      {(Object.keys(SEAT_FIELDS) as (keyof typeof SEAT_FIELDS)[]).map((field) => <SuggestionInput key={field}
        label={SEAT_FIELDS[field]} name={`${index}:${field}`} choices={choices[field]} value={held[index]?.[field]?.[0]} />)}
      {keys.map((key) => <SuggestionInput key={key} label={`Label: ${key}`} name={`${index}:label:${key}`}
        choices={Object.hasOwn(observed.labels, key) ? observed.labels[key] : []} value={held[index]?.labels?.[key]?.[0]} />)}
    </fieldset>)}
    <div className="flex flex-wrap items-end gap-2">
      {team && <Button size="sm" type="button" onClick={() => setSecond(!second)}>{second ? "Remove second seat filter" : "Add second seat filter"}</Button>}
      <label className="grid gap-1">Minimum score<input className="input w-28" type="number" step="any" name="min_score" defaultValue={filters?.min_score} /></label>
      <label className="grid gap-1">Maximum score<input className="input w-28" type="number" step="any" name="max_score" defaultValue={filters?.max_score} /></label>
      <label className="flex items-center gap-2 py-1"><input type="checkbox" name="include_unscored" defaultChecked={filters?.include_unscored} />Include unscored</label>
      <Button variant="primary" size="sm" type="submit">Apply filters</Button>
    </div>
    {rangeError && <p role="alert" className="text-warn">Minimum score must be at most the maximum score.</p>}
  </form>;
}

/** Present the workflow controls supported by this authorized owner and page. */
export function TeamFacetBar({ workflows, rows, scope }: { workflows?: Workflows; rows: CompetitorRow[]; scope: ReturnType<typeof useWorkflowScope> }) {
  const team = workflows?.modes.includes("team") ?? false;
  const mixed = workflows?.modes.includes("mixed") ?? false;
  const multiStep = workflows?.modes.includes("multi_step") ?? false;
  const steps = workflows?.steps ?? [];
  const counts = workflows?.counts ?? {};
  const unresolved = counts.unresolved ?? 0;
  if (!team && !multiStep && !unresolved) return null;
  const { filters, groupBy, setScope } = scope;
  const fields = team ? [...GROUP_FIELDS, ...(workflows?.label_keys ?? []).map((key) => [`label:${key}`, `Label: ${key}`])] : GROUP_FIELDS.slice(-1);
  const kinds = KINDS.filter(([kind]) => kind === "all" || (kind === "unresolved" ? unresolved > 0 : kind === "single" ? mixed : team));

  return <section aria-label="Workflow leaderboard" className="space-y-3 rounded border border-border-soft bg-panel p-3 text-sm">
    <div className="flex flex-wrap items-center gap-2">
      {team && !mixed && <Chip tone="ok">Team leaderboard</Chip>}
      {multiStep && <Chip tone="ok">Multi-step</Chip>}
      {(mixed || unresolved > 0) && <div role="group" aria-label="Competitor kind" className="flex flex-wrap gap-2">
        {kinds.map(([kind, label]) => <Button key={kind} type="button" size="sm"
          aria-pressed={(filters?.competitor_kind ?? "all") === kind}
          className="aria-pressed:border-accent aria-pressed:bg-accent-dim aria-pressed:text-accent"
          onClick={() => setScope({ ...filters, competitor_kind: kind }, groupBy)}>
          {label} ({kind === "all" ? KINDS.slice(1).reduce((total, [kind]) => total + (counts[kind] ?? 0), 0) : counts[kind] ?? 0})
        </Button>)}
      </div>}
      {steps.length > 0 && <label className="flex items-center gap-2">Step
        <select aria-label="Step" className="input" value={filters?.step ?? ""} onChange={(event) => setScope({ ...filters, step: event.target.value || undefined }, groupBy)}>
          <option value="">Overall</option>{steps.map((step) => <option key={step}>{step}</option>)}
        </select>
      </label>}
      <label className="flex items-center gap-2">Group by
        <select aria-label="Group by" className="input" value={groupBy} onChange={(event) => setScope(filters, event.target.value)}>
          <option value="">None</option>{fields.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>
    </div>
    <FilterForm key={JSON.stringify([filters?.seat_filters, filters?.min_score, filters?.max_score, filters?.include_unscored])}
      filters={filters} rows={rows} workflows={workflows} team={team} apply={(next) => setScope(next, groupBy)} />
    {filters && <Button size="sm" type="button" onClick={() => setScope(undefined, groupBy)}>Clear filters</Button>}
  </section>;
}

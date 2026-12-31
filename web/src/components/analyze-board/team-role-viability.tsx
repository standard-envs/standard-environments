import { useState } from "react";
import { MATCH_MEASURES, type ActorMeasureGroup, type TeamAppearance, type TeamMatch } from "@/data/analyze-team";
import { displayModelName } from "@/lib/self-hosted";
import { ChoiceCard, useCardChoice } from "./card-choices";
import { harnessesDiffer, type Model } from "./board-model";
import { MetricGroup, SeatScoreCell, measureColumns, workflowSelect, workflowValue } from "./team-actor-metrics";

const FACETS = { role: "Role", cli: "Harness", model: "Model", reasoning: "Reasoning" } as const;
type Runtime = Pick<TeamAppearance, keyof typeof FACETS | "labels">;
type Filters = Record<string, string>;

/** A stored runtime meets every selected facet on the same role bucket or seat. */
function matches(runtime: Runtime, filters: Filters) {
  return Object.entries(filters).every(([key, value]) => key.startsWith("label:")
    ? runtime.labels?.[key.slice(6)] === value : runtime[key as keyof typeof FACETS] === value);
}

/** A table of single-seat substitutions with the stored baseline and comparison for each measure. */
function MatchedSubstitutions({ rows, model }: { rows: TeamMatch[]; model: Model }) {
  return rows.length ? <div className="overflow-auto">
    <table aria-label="Matched Substitutions" className="w-full text-left text-sm [&_td]:p-2 [&_th]:p-2">
      <thead className="text-muted"><tr>
        {["Seat", "Baseline team", "Comparison team", "Fixed seats", "Measure", "Shared tasks", "Baseline", "Comparison", "Change"].map((label) =>
          <th key={label} scope="col">{label}</th>)}
      </tr></thead>
      <tbody>{rows.flatMap(({ config_a, config_b, seat_name, fixed_seats, metrics }) =>
        (Object.entries(MATCH_MEASURES) as [keyof typeof MATCH_MEASURES, readonly [string, string]][]).flatMap(([key, [label, unit]]) => {
          const metric = metrics[key];
          if (!metric) return [];
          const sign = metric.delta > 0 ? "+" : "";
          return <tr key={JSON.stringify([config_a, config_b, seat_name, key])} className="border-t border-border-soft">
            <th scope="row">{seat_name}</th><td>{model.label[config_a]}</td><td>{model.label[config_b]}</td><td>{fixed_seats}</td>
            <td>{label}</td><td>{metric.shared_tasks}</td><td>{workflowValue(unit, metric.mean_a)}</td>
            <td>{workflowValue(unit, metric.mean_b)}</td><td>{sign}{workflowValue(unit, metric.delta)}</td>
          </tr>;
        }))}</tbody>
    </table>
  </div> : <p role="status" className="text-sm text-muted">No matching substitutions.</p>;
}

/** The role bucket retains its shipped dimensions when filters hide other buckets. */
function Appearances({ rows }: { rows: TeamAppearance[] }) {
  const [group, choose] = useCardChoice<ActorMeasureGroup>("metrics", "Time and speed");
  const columns = measureColumns(rows, group, harnessesDiffer(rows.map((row) => row.cli)));
  return <div className="space-y-3">
    <MetricGroup group={group} choose={choose} />
    {rows.length ? <div className="overflow-auto">
      <table aria-label="All Appearances" className="w-full whitespace-nowrap text-left text-sm [&_td]:p-2 [&_th]:p-2">
        <thead className="text-muted"><tr>
          {["Role", "Labels", "Model", "Reasoning", "Harness", "Lineups", "Seat instances", "Seat score", ...columns.map((column) => column.label)].map((label) =>
            <th key={label} scope="col">{label}</th>)}
        </tr></thead>
        <tbody>{rows.map((row) => <tr key={JSON.stringify([row.role, row.labels, row.model, row.reasoning, row.cli])} className="border-t border-border-soft">
          <th scope="row">{row.role || "–"}</th><td>{Object.entries(row.labels ?? {}).map(([key, value]) => `${key}: ${value}`).join(" · ") || "–"}</td>
          <td>{displayModelName(row.model) || "–"}</td><td>{row.reasoning || "–"}</td><td>{row.cli || "–"}</td>
          <td>{row.lineups}</td><td>{row.seat_instances}</td><td><SeatScoreCell fields={row} /></td>
          {columns.map(({ label, value }) => <td key={label} className="font-mono">{value(row)}</td>)}
        </tr>)}</tbody>
      </table>
    </div> : <p role="status" className="text-sm text-muted">No matching appearances.</p>}
  </div>;
}

/** Filter stored role buckets and separately show matched team changes. */
export function TeamRoleViability({ model }: { model: Model }) {
  const [requested, setFilters] = useState<Filters>({});
  const [matched, setMatched] = useState(false);
  const roles = model.d.team_roles;
  const appearances = roles?.appearances ?? [];
  const paired = (roles?.matched_substitutions ?? []).filter(({ config_a, config_b }) => model.cfg[config_a] && model.cfg[config_b]);
  const seatsOf = ({ config_a, config_b, seat_name }: TeamMatch) => [config_a, config_b].flatMap((config) =>
    model.cfg[config].team?.seats[seat_name] ?? []);
  const choices = new Map<string, Set<string>>();
  for (const row of [...appearances, ...paired.flatMap(seatsOf)]) {
    for (const [key, value] of [...Object.keys(FACETS).map((key) => [key, row[key as keyof typeof FACETS]] as const),
      ...Object.entries(row.labels ?? {}).map(([key, value]) => [`label:${key}`, value] as const)]) {
      if (!value) continue;
      const options = choices.get(key) ?? new Set<string>();
      options.add(value);
      choices.set(key, options);
    }
  }
  const filters = Object.fromEntries(Object.entries(requested).filter(([key, value]) => choices.get(key)?.has(value)));
  const buttons = ["All Appearances", "Matched Substitutions"];
  return <div className="space-y-4 rounded border border-border-soft bg-panel p-3">
    <div className="flex flex-wrap gap-3">
      {[...choices].map(([key, options]) => <label key={key} className="flex items-center gap-2 text-sm">
        {FACETS[key as keyof typeof FACETS] ?? `Label · ${key.slice(6)}`}
        <select className={workflowSelect} value={filters[key] ?? ""} onChange={(event) => setFilters({ ...filters, [key]: event.target.value })}>
          <option value="">All</option>{[...options].sort().map((value) => <option key={value} value={value}>
            {key === "model" ? displayModelName(value) : value}
          </option>)}
        </select>
      </label>)}
    </div>
    <div role="group" aria-label="Role comparison" className="flex flex-wrap gap-2">
      {buttons.map((label, i) => <button key={label} type="button" aria-pressed={matched === Boolean(i)}
        className="rounded border border-border-soft px-3 py-1.5 text-sm text-accent aria-pressed:border-accent"
        onClick={() => setMatched(Boolean(i))}>{label}</button>)}
    </div>
    {matched ? <MatchedSubstitutions model={model} rows={paired.filter((row) =>
      !Object.keys(filters).length || seatsOf(row).some((seat) => matches(seat, filters)))} />
      : <ChoiceCard id="team-role-appearances"><Appearances rows={appearances.filter((row) => matches(row, filters))} /></ChoiceCard>}
  </div>;
}

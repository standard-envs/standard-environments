"use client";

import { useEffect, useState, type ReactNode } from "react";
import { LeaderboardColumns, useLeaderboardColumns } from "@/components/leaderboard-columns";
import { TeamRosterDisclosure } from "@/components/team-analytics/team-roster-disclosure";
import { comparisonCompetitor, stepScore, WorkflowTableRows } from "@/components/team-analytics/workflow-table";
import { RowLink } from "@/components/ui/row-link";
import { effortLabel } from "@/lib/effort-label";
import { taskPageHref } from "@/lib/task-links";
import { FourRowScroll } from "@/components/four-row-scroll";
import { leaderboardCostLabel, leaderboardDurationLabel, leaderboardRoundUsageCells, leaderboardTokenLabel, leaderboardUsageTitle } from "@/lib/leaderboard-usage";
import { frozenSuffix, judgesText, optionsText } from "@/lib/leaderboard-format";
import { evidenceSchema, type BenchmarkLeaderboardRow } from "@/data/custom-benchmark-leaderboard";
import { GROUP_OWNERS } from "@/data/leaderboard-group-owners";
import { useZeroReadClient, zeroReadQueries } from "@/lib/zero-reads";
import { fetchModelGroupPage, type ModelGroupAudience, type ModelGroupLeaderboardRow } from "@/data/leaderboard-model-groups";
import { LEADERBOARD_SORT_COLUMNS, nextLeaderboardSort } from "@/lib/leaderboard-sort";
import type { FacetFilters } from "@/lib/leaderboard-facets";

const GROUP_COLUMN = { id: null, label: "Group" } as const;
const DETAILS_COLUMN = { id: null, label: "Details" } as const;
type ColumnLabel = (typeof LEADERBOARD_SORT_COLUMNS)[number]["label"] | typeof GROUP_COLUMN.label | typeof DETAILS_COLUMN.label | `pass@${string}`;
type Column = { id: string | null; label: ColumnLabel };
type LeaderboardTableRow = BenchmarkLeaderboardRow & Partial<Pick<ModelGroupLeaderboardRow, "model_group_id" | "model_group_name">>;

/** Each column's heading and the sort id the API knows it by; Details has none. */
function leaderboardColumns(ks: readonly string[]): Column[] {
  return [
    ...LEADERBOARD_SORT_COLUMNS,
    ...ks.map(/** Label each pass-at-k column. */ (k) => ({ id: `pass@${k}`, label: `pass@${k}` as const })),
    DETAILS_COLUMN,
  ];
}

/** A heading that cycles its column through descending, ascending and unsorted. */
function SortHeader({ column, sort, onSort }: { column: Column; sort: readonly string[]; onSort: (column: string) => void }) {
  if (column.id === null) return <th className="p-2">{column.label}</th>;
  const id = column.id;
  const priority = sort.findIndex(/** Find this column's place in the order. */ (item) => item.startsWith(`${id}:`));
  const descending = priority >= 0 && sort[priority].endsWith(":desc");
  const state = priority < 0 ? "" : `, sorted ${descending ? "descending" : "ascending"}${sort.length > 1 ? `, priority ${priority + 1}` : ""}`;
  return (
    <th className="p-2" aria-sort={priority === 0 ? (descending ? "descending" : "ascending") : "none"}>
      <button type="button" className="text-left hover:text-text" aria-label={`${column.label}${state}`}
        title={priority < 0 ? "Sort descending" : descending ? "Sort ascending" : "Remove this sort"} onClick={/** Advance this column's sort. */ () => onSort(id)}>
        {column.label}{priority >= 0 ? (descending ? " ↓" : " ↑") : ""}{priority >= 0 && sort.length > 1 ? <sup>{priority + 1}</sup> : null}
      </button>
    </th>
  );
}

/** The active order, each key removable on its own, and a reset to rank order. */
function SortBar({ sort, columns, setSort }: { sort: readonly string[]; columns: readonly Column[]; setSort: (next: readonly string[]) => void }) {
  if (!sort.length) return null;
  return (
    <div role="group" aria-label="Leaderboard sort" className="flex flex-wrap items-center gap-2 text-xs">
      <span className="text-muted">Sorted by</span>
      {sort.map(/** Render one sort key with its remove button. */ (item, index) => {
        const [id, direction] = item.split(":");
        const label = columns.find(/** Match the key to its heading. */ (column) => column.id === id)?.label ?? id;
        return (
          <span key={id} className="rounded border border-border-soft px-2 py-0.5">
            {index + 1}. {label} {direction === "desc" ? "↓" : "↑"}{" "}
            <button type="button" aria-label={`Remove ${label} sort`} onClick={/** Drop this key; later keys move up. */ () => setSort(sort.filter((other) => other !== item))}>×</button>
          </span>
        );
      })}
      <span className="text-muted">· Rank stays the mean-score rank.</span>
      <button type="button" onClick={/** Return to rank order. */ () => setSort([])}>Clear sort</button>
    </div>
  );
}

/** Show the model and its uniform or mixed execution-setting labels. */
export function modelLabel(configuration: BenchmarkLeaderboardRow["configuration"]) {
  const quantization = configuration.modelQuantization ? ` · ${configuration.modelQuantization}` : "";
  return `${configuration.modelName}${quantization}${frozenSuffix(configuration)}`;
}

// Review: Standard and the shared table both render Evidence; it owns the live and
// offline reads' shared identity, cancellation and reconnect cleanup.
/** Inspect the exact settings and task grades behind one ranked configuration. */
export function Evidence({ row, benchmarkId, ownerKind = "custom", audience, offset = 0, sort = [], filters }: {
  row: LeaderboardTableRow; benchmarkId: string; ownerKind?: "custom" | "dataset"; audience?: ModelGroupAudience; offset?: number; sort?: readonly string[]; filters?: FacetFilters;
}) {
  const [open, setOpen] = useState(false);
  const zero = useZeroReadClient();
  const args = row.evidence_ref && row.evidence_part ? {...row.evidence_ref, part: row.evidence_part} : undefined;
  const argsKey = args ? JSON.stringify(args) : "";
  const sortKey = sort.join(",");
  const filterKey = filters && JSON.stringify(filters);
  const key = argsKey ? JSON.stringify([argsKey, benchmarkId, ownerKind, audience, offset, sortKey, filterKey,
    row.configuration_id, row.model_group_id, row.evidence_count, row.evidence_digest]) : "";
  const [answer, setAnswer] = useState<{key: string; zero: typeof zero; evidence: BenchmarkLeaderboardRow["evidence"] | null}>();
  const [opened, setOpened] = useState<{key: string; zero: typeof zero; offline: boolean}>();
  let offlineState: "live" | "changed" | "read" = "live";
  if (open && zero && opened && zero.connection.state.current.name !== "connected") {
    if (opened.key !== key || opened.zero !== zero) offlineState = "changed";
    else if (opened.offline) offlineState = "read";
  }
  const fallback = offlineState === "read";
  useEffect(/** Subscribe only to the part matching this open row. */ () => {
    if (!open || !zero || !key || offlineState !== "live") return;
    let active = true;
    const view = zero.materialize(zeroReadQueries.leaderboards.evidence(JSON.parse(argsKey)), {ttl: 0});
    const unsubscribe = view.addListener(/** Accept only the part named by this page. */ (rows, resultType) => {
      if (!active) return;
      const parsed = evidenceSchema.safeParse(rows[0]?.content);
      if (parsed.success && (row.evidence_digest == null || rows[0]?.digest === row.evidence_digest) && parsed.data.length === row.evidence_count) setAnswer({key, zero, evidence: parsed.data});
      else if (resultType === "complete") setAnswer({key, zero, evidence: null});
    });
    return /** Withdraw the part when the open row changes. */ () => {active = false; unsubscribe(); view.destroy();};
  }, [open, zero, key, argsKey, offlineState, row.evidence_count, row.evidence_digest]);
  useEffect(/** Follow reconnection for both an offline read and a changed identity. */ () => {
    if (!open || !zero) return;
    const state = zero.connection.state;
    let wasOffline = state.current.name !== "connected";
    const resume = /** Hand the open panel back to its live part on reconnect. */ (next: {name: string}) => {
      if (next.name === "connected") {
        setOpened(/** Track the identity that the connected replica can now answer. */ previous => previous?.key === key && previous.zero === zero && !previous.offline ? previous : {key, zero, offline: false});
        if (wasOffline && (opened?.offline || opened?.key !== key || opened?.zero !== zero)) setAnswer(undefined);
      }
      wasOffline = next.name !== "connected";
    };
    const unsubscribe = state.subscribe(resume);
    resume(state.current);
    return unsubscribe;
  }, [open, zero, key, opened]);
  useEffect(/** Read the authorized page once when the panel opens disconnected. */ () => {
    if (!fallback || !zero || zero.connection.state.current.name === "connected") return;
    let active = true;
    const controller = new AbortController();
    /** Read this row from the existing authorized page once while Zero is disconnected. */
    const read = async () => {
      const selection = (JSON.parse(argsKey) as NonNullable<typeof args>).page;
      const order = sortKey ? sortKey.split(",") : [];
      const filter = filterKey ? JSON.parse(filterKey) as FacetFilters : undefined;
      const page = "settingsId" in selection
        ? await fetchModelGroupPage(ownerKind, benchmarkId, audience ?? "custom", offset, order, controller.signal, undefined, filter)
        : await GROUP_OWNERS[ownerKind].page(benchmarkId, {revision: null, offset, signal: controller.signal,
          groupId: selection.groupId, partitionId: selection.partitionId, sort: order, ...(filter && { filters: filter })});
      const match = [...page.items, ...page.incomplete].find(/** Match the requested configuration or model group. */ item => row.model_group_id
        ? "model_group_id" in item && item.model_group_id === row.model_group_id : item.configuration_id === row.configuration_id);
      return match && (row.evidence_digest == null || match.evidence_digest === row.evidence_digest) && match.evidence.length === row.evidence_count ? match.evidence : null;
    };
    void read().then(/** Retain an answer only while this disconnected read is current. */ evidence => {if (active && zero.connection.state.current.name !== "connected") setAnswer({key, zero, evidence});},
      /** Report a failed read without retrying it. */ () => {if (active && zero.connection.state.current.name !== "connected") setAnswer({key, zero, evidence: null});});
    return /** Discard this read when its identity or connection changes. */ () => {active = false; controller.abort();};
  }, [fallback, zero, key, argsKey, ownerKind, benchmarkId, audience, offset, sortKey, filterKey, row.model_group_id, row.configuration_id, row.evidence_count, row.evidence_digest]);
  let evidence: BenchmarkLeaderboardRow["evidence"] | null | undefined = row.evidence;
  if (key && !zero) evidence = null;
  else if (key) evidence = answer?.key === key && answer.zero === zero && open ? answer.evidence : offlineState === "changed" ? null : undefined;
  else if (row.evidence_part && row.evidence_count !== row.evidence.length) evidence = null;
  return (
    <details onToggle={/** Use REST only when this panel opens while its replica is down. */ (event) => {
      const next = event.currentTarget.open;
      setOpen(next);
      if (!next) {setOpened(undefined); setAnswer(undefined);}
      else if (key && zero?.connection?.state.current) setOpened({key, zero, offline: zero.connection.state.current.name !== "connected"});
    }}>
      <summary className="inline-flex cursor-pointer rounded border border-border px-2 py-1 text-accent hover:bg-elev">Details</summary>
      <p className="my-2 whitespace-normal">
        Provider: {row.configuration.modelProvider} · {optionsText(row.configuration.agentOptions)} · Judges: {judgesText(row.configuration.judges)}
      </p>
      {row.original_configurations.length > 1 && <p className="my-2 whitespace-normal">Execution settings vary across contributing runs. Original configurations retain each variant.</p>}
      {row.original_configurations.length > 0 && <details><summary>Original configurations ({row.original_configurations.length})</summary><pre className="whitespace-pre-wrap">{JSON.stringify(row.original_configurations, null, 2)}</pre></details>}
      {row.usage?.per_round && <div className="my-2 whitespace-normal" title={leaderboardUsageTitle(row.usage)}>
        <p>{row.usage.rounds ? "Per round" : "So far"}: input tokens {leaderboardTokenLabel(row.usage.per_round.input_tokens)} · output tokens {leaderboardTokenLabel(row.usage.per_round.output_tokens)} · cached input {leaderboardTokenLabel(row.usage.per_round.cached_input_tokens)} (included in input)</p>
        <p>Average trial completion: {leaderboardDurationLabel(row.usage.average_completion_seconds)} · {row.usage.completion_duration_covered_attempts}/{row.usage.scored_attempts} attempts. Includes setup and grading; excludes queue time and earlier retries.</p>
        <p>{row.usage.rounds ? `Means per complete round over ${row.usage.rounds} ${row.usage.rounds === 1 ? "round" : "rounds"}.` : "No complete round yet."} Across all {row.usage.scored_attempts} scored attempts, earlier retried attempts not counted: {leaderboardTokenLabel(row.usage.total_tokens)} tokens · {leaderboardCostLabel(row.usage, row.usage.cost_usd)}. Total tokens = input + output.</p>
        <p>{row.usage.retained_metrics?.pricing_basis}</p>
      </div>}
      <p className="my-2 break-all">Configuration: {row.configuration_id}</p>
      {/* Review: the app uses green for status, amber for notices and accent for actions. */}
      {open && <>
      {evidence === undefined && <p role="status" className="text-ok">Loading task grades…</p>}
      {evidence === null && <p role="alert" className="text-warn">Task grades are unavailable.</p>}
      <FourRowScroll label={`Task grades by round for ${row.configuration_id.slice(7, 19)}`}>
      <table className="w-full text-left">
        <caption className="text-left">Task grades by round</caption>
        <thead><tr><th>Task</th><th>Round</th><th>Grade</th><th>Completion</th><th>Evidence</th></tr></thead>
        <tbody>
          {evidence?.map(/** Render the original task grade and its evidence links. */ (item) => (
            <tr key={item.trial_id}>
              <td><RowLink href={taskPageHref(item.task_id)}>{item.task_name}</RowLink>{item.task_version != null && <span> · v{item.task_version}</span>}{item.task_digest && <span className="block text-faint">{item.task_digest.slice(7, 19)}</span>}</td>
              <td>{item.round_number}</td>
              <td>{item.score.toFixed(4)}</td>
              <td>{leaderboardDurationLabel(item.completion_seconds)}</td>
              <td>
                {ownerKind === "custom" && <><RowLink className="underline" href={`/benchmarks/custom/${benchmarkId}?view=runs&group=${item.group_id}`}>Run</RowLink>{" · "}</>}
                <RowLink className="underline" href={`/trials/${item.trial_id}`}>Trial</RowLink>
                {item.configuration_id && <span className="block text-faint">Config {item.configuration_id.slice(7, 19)}</span>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      </FourRowScroll>
      </>}
    </details>
  );
}

/** Render shared score, usage and evidence columns for either grouping mode. */
export function LeaderboardTable({ rows, benchmarkId, ownerKind = "custom", modelGroups = false, audience, offset = 0, sort, setSort, filters, groupBy, step, total }: {
  rows: LeaderboardTableRow[]; benchmarkId: string; ownerKind?: "custom" | "dataset"; modelGroups?: boolean;
  audience?: ModelGroupAudience; offset?: number;
  sort: readonly string[]; setSort: (next: readonly string[]) => void;
  filters?: FacetFilters; groupBy?: string; step?: string; total?: number;
}) {
  const { hidden, toggle } = useLeaderboardColumns<ColumnLabel>();
  const displayedRanks = new Map<string, Set<number | null>>();
  for (const row of rows) {
    // Only ranked rows can tie: an unfinished row's mean so far holds no rank to tell apart.
    if (row.rank === null) continue;
    const label = row.mean_score?.toFixed(4) ?? "";
    const ranks = displayedRanks.get(label) ?? new Set<number | null>();
    ranks.add(row.rank);
    displayedRanks.set(label, ranks);
  }
  const ks = [...new Set(rows.flatMap(/** Collect the pass-at-k columns present in these rows. */ (row) => Object.keys(row.pass_at_k)))]
    .sort(/** Order pass-at-k columns by increasing k. */ (a, b) => Number(a) - Number(b));
  const columns = leaderboardColumns(ks);
  if (modelGroups) columns.splice(1, 0, GROUP_COLUMN);
  const visible = columns.filter((column) => !hidden.has(column.label));

  return (
        <div className="space-y-2">
          <LeaderboardColumns labels={columns.map((column) => column.label)} hidden={hidden} toggle={toggle} />
          <SortBar sort={sort} columns={columns} setSort={setSort} />
          <div className="overflow-x-auto">
          <table aria-label="Ranked configurations" className="w-full bg-[color:color-mix(in_oklab,var(--panel),gray_12%)] text-left font-mono text-xs">
            <thead className="bg-[color:color-mix(in_oklab,var(--panel),gray_20%)]"><tr>{visible.map(/** Render a sortable leaderboard column heading. */ (column) => <SortHeader key={column.label} column={column} sort={sort} onSort={/** Cycle this column in the URL's order. */ (id) => setSort(nextLeaderboardSort(sort, id))} />)}{step && <th scope="col" className="p-2">Step score · {step}</th>}</tr></thead>
            <WorkflowTableRows rows={rows} competitor={comparisonCompetitor} groupBy={groupBy} step={step} total={total} columnCount={visible.length + Number(!!step)}
              render={/** Render one configuration and its evidence; an unfinished one in the lighter font. */ (row) => {
                const usage = leaderboardRoundUsageCells(row, row.usage);
                let competitor: ReactNode;
                if (row.team) competitor = <TeamRosterDisclosure team={row.team} />;
                else if (row.competitor_kind === "unresolved") competitor = "Unresolved";
                else competitor = modelLabel(row.configuration);
                return (
                <tr key={row.model_group_id ?? row.configuration_id} className={`border-t border-border-soft align-top${row.unfinished ? " text-muted" : ""}`}>
                  {!hidden.has("Rank") && <td className="p-2">{row.rank ?? "—"}</td>}
                  {modelGroups && !hidden.has("Group") && <td className="p-2">{row.model_group_name}</td>}
                  {!hidden.has("Model") && <td className="p-2">{competitor}</td>}
                  {!hidden.has("Harness / version") && <td className="p-2">{row.team ? "—" : `${row.configuration.harness} / ${row.configuration.harnessVersion}`}</td>}
                  {!hidden.has("Reasoning") && <td className="p-2">{row.team ? "—" : effortLabel(row.configuration)}</td>}
                  {!hidden.has("Mean score") && <td className="p-2" title={row.mean_score?.toFixed(12)}>
                    {row.mean_score?.toFixed((displayedRanks.get(row.mean_score.toFixed(4))?.size ?? 0) > 1 ? 12 : 4)}
                  </td>}
                  {!hidden.has("Rounds") && <td className="p-2">{row.completed_rounds}</td>}
                  {!hidden.has("Tasks") && <td className="p-2">{row.covered_tasks}/{row.task_count}</td>}
                  {!hidden.has("Tokens / round") && <td className="p-2" title={usage.title}>{usage.tokens}</td>}
                  {!hidden.has("Completion time / round") && <td className="p-2" title={usage.title}>{usage.duration}</td>}
                  {!hidden.has("Cost / round") && <td className="p-2" title={usage.title}>{usage.cost}</td>}
                  {ks.filter((k) => !hidden.has(`pass@${k}`)).map(/** Render the configuration pass-at-k estimate. */ (k) => (
                    <td className="p-2" key={k}>
                      {row.pass_at_k[k] === undefined ? "—" : `${(100 * row.pass_at_k[k]).toFixed(2)}%`}
                    </td>
                  ))}
                  {!hidden.has("Details") && <td className="p-2"><Evidence row={row} benchmarkId={benchmarkId} ownerKind={ownerKind} audience={audience} offset={offset} sort={sort} filters={filters} /></td>}
                  {step && <td className="p-2">{stepScore(row.step_scores, step)}</td>}
                </tr>
              ); }} />
          </table>
          </div>
        </div>
  );
}

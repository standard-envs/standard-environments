import { z } from "zod";
import { hasFacetFilters, matchingIndices, replicaCompetitors, workflowPending, type Workflows } from "@/data/leaderboard-filters";
import { extractWorkflowFacets, type CompetitorRow, type FacetFilters } from "./leaderboard-facets";
import { byCodePoint } from "./by-code-point";
import {
  datasetLeaderboardFromWire,
  type DatasetLeaderboardPage,
  type DatasetLeaderboardQuery,
} from "@/data/dataset-client";

const publicRowSchema = z.object({
  contributor_shares: z.array(z.object({
    user_id: z.string().nullable(), attributed: z.boolean(), task_count: z.number(),
  })),
  round_key: z.object({
    config_digest: z.string(), round_pool: z.string(), round_number: z.number(),
  }).optional(),
}).passthrough();

type Row = {
  readonly rank?: number;
  readonly publicRow?: unknown;
  readonly roundId?: string | null;
  readonly completedRound?: { readonly latestAnalysisId?: string | null } | null;
  readonly missingOrdinals?: readonly number[] | null;
};
type Header = {
  readonly building?: boolean;
  readonly workflows?: Workflows;
  /** The modes its public tasks declare; null on a header no build or start pass has filled. */
  readonly taskModes?: readonly ("single" | "team" | "multi_step")[] | null;
  readonly taskCount?: number | null;
  readonly completeRoundCount: number;
  readonly scoresUpdating: boolean;
  readonly scoresStale: boolean;
  readonly completedRows: readonly Row[];
  readonly incompleteRows: readonly Row[];
};
type Member = {
  readonly ordinal: number;
  readonly taskId: string;
  readonly org: string;
  readonly name: string;
  readonly version: number;
};
type Options = {
  readonly names: ReadonlyMap<string, string | null>;
  /** Current missing-task members, or `null` while the window is still pending on Zero. */
  readonly members: readonly Member[] | null;
  readonly query?: DatasetLeaderboardQuery;
};

/** Fill the contributor labels that REST resolves when it reads a stored row. */
function publicRow(row: Row, names: Options["names"]) {
  const { contributor_shares, ...value } = publicRowSchema.parse(row.publicRow);
  delete value.workflow_enriched;
  return {
    ...value,
    contributors: contributor_shares.map((share) => ({
      name: share.attributed ? (share.user_id && names.get(share.user_id)?.trim()) || "Contributor" : "Imported",
      task_count: share.task_count,
    })),
  };
}

/** Compare a held public key with the key already serialized in an incomplete row. */
function matchesHeld(row: { readonly round_key?: DatasetLeaderboardQuery["heldRound"] }, held: DatasetLeaderboardQuery["heldRound"]): boolean {
  return !!held && !!row.round_key && row.round_key.config_digest === held.config_digest
    && row.round_key.round_pool === held.round_pool && row.round_key.round_number === held.round_number;
}

const EMPTY_ORDINALS: readonly number[] = [];

/** Select the active incomplete Zero row and visible missing-task ordinals with REST offset clamping. */
export function selectZeroIncompleteRow<R extends Row>(rows: readonly R[], query: DatasetLeaderboardQuery = {}) {
  const requested = query.incompleteOffset ?? 0;
  const missingLimit = query.missingLimit ?? 20;
  const heldIndex = query.section === "completed" || !query.heldRound ? -1
    : rows.findIndex(/** Match the held public key. */ (r) => matchesHeld((r.publicRow ?? {}) as { round_key?: DatasetLeaderboardQuery["heldRound"] }, query.heldRound));
  const clamped = query.section !== "completed" && heldIndex < 0 && requested > 0 && requested >= rows.length;
  let index = requested;
  if (heldIndex >= 0) index = heldIndex;
  else if (clamped) index = Math.max(0, rows.length - 1);
  const missingOffset = clamped ? 0 : (query.missingOffset ?? 0);
  const row = query.section === "completed" ? undefined : rows[index];
  return { row, index, incompleteOffset: clamped ? index : requested, missingOffset, missingLimit, wanted: row?.missingOrdinals ? row.missingOrdinals.slice(missingOffset, missingOffset + missingLimit) : EMPTY_ORDINALS };
}

// Review finding (read REST while `declared` is null) shown invalid: David ruled out an API fallback here
// (STA-1949), the worker's start pass fills it, and no filter is cleared unless the page is refused or withdrawn.
/** Describe the unfiltered rounds and the modes the tasks declare, as REST's `workflow_descriptor` joins them. */
function pageWorkflows(rows: CompetitorRow[], declared: Header["taskModes"]): NonNullable<Workflows> {
  const { roles, labels, steps, kinds } = extractWorkflowFacets(rows);
  const { single = 0, team = 0, unresolved = 0 } = kinds;
  const modes: NonNullable<Workflows>["modes"] = [];
  if (single || declared?.includes("single")) modes.push("single");
  if (team || declared?.includes("team")) modes.push("team");
  if (steps.length || declared?.includes("multi_step")) modes.push("multi_step");
  if (modes.includes("single") && modes.includes("team")) modes.push("mixed");
  return { modes, roles, label_keys: Object.keys(labels).sort(byCodePoint), steps, counts: { single, team, unresolved } };
}

// Review finding (give the declared modes when `rows` is unreadable) shown invalid: that page's steps are
// unknown, and `workflows` with an empty step list would clear the step filter of a shared link.
/** Select the same rounds for paging, contributor names and missing-task membership. */
export function selectZeroRounds<H extends Header>(header: H, filters?: FacetFilters): H | undefined {
  const { completedRows, incompleteRows } = header;
  const documents = [...completedRows, ...incompleteRows].map((row) => row.publicRow);
  if (workflowPending(documents, filters)) {
    return { ...header, building: true, workflows: undefined, completedRows: [], incompleteRows: [], completeRoundCount: 0 };
  }
  const rows = replicaCompetitors(documents);
  if (!rows || completedRows.length !== header.completeRoundCount) return hasFacetFilters(filters) ? undefined : header;
  const workflows = pageWorkflows(rows, header.taskModes);
  if (!hasFacetFilters(filters)) return { ...header, workflows };
  const matches = matchingIndices(rows, filters);
  if (!matches) return undefined;
  const completed = completedRows.flatMap((row, index) => matches.has(index) ? [{ ...row, rank: index + 1 }] : []);
  return { ...header, workflows, completedRows: completed, completeRoundCount: completed.length,
    incompleteRows: incompleteRows.filter((_, index) => matches.has(completedRows.length + index)) };
}

/** Map a published Zero board and its current missing-task window to the REST client shape. */
export function zeroDatasetRoundsToPage(header: Header, options: Options): DatasetLeaderboardPage | undefined {
  const selected = selectZeroRounds(header, options.query?.filters);
  return selected && selectedZeroRoundsToPage(selected, options);
}

/** Page the selected rounds after resolving their contributors and missing tasks. */
export function selectedZeroRoundsToPage(header: Header, { names, members, query = {} }: Options): DatasetLeaderboardPage | undefined {
  if (header.taskCount == null) return undefined;
  const showCompleted = query.section !== "progress";
  const showProgress = query.section !== "completed";
  const incomplete = showProgress ? header.incompleteRows.map((row) => publicRow(row, names)) : [];
  const { index, incompleteOffset, missingLimit, missingOffset, wanted } = selectZeroIncompleteRow(showProgress ? header.incompleteRows : [], query);
  const selected = incomplete[index];
  const source = header.incompleteRows[index];
  let progress = null;
  if (selected && source) {
    if (!source.missingOrdinals) return undefined;
    const byOrdinal = members ? new Map(members.map((member) => [member.ordinal, member])) : undefined;
    if (byOrdinal && (byOrdinal.size !== members!.length || members!.length !== wanted.length || wanted.some((ordinal) => !byOrdinal.has(ordinal)))) return undefined;
    progress = {
      ...selected,
      missing_task_total: source.missingOrdinals.length,
      missing_task_limit: missingLimit,
      missing_task_offset: missingOffset,
      missing_tasks: byOrdinal ? wanted.map((ordinal) => {
        const member = byOrdinal.get(ordinal)!;
        return { task_id: member.taskId, name: `${member.org}/${member.name}`, task_version: member.version };
      }) : [],
    };
  }
  const offset = query.offset ?? 0;
  const completedRows = query.limit == null ? header.completedRows.slice(offset) : header.completedRows.slice(offset, offset + query.limit);
  return datasetLeaderboardFromWire({
    workflows: header.workflows,
    items: showCompleted ? completedRows.map((row) => ({
      ...publicRow(row, names), rank: row.rank, round_id: row.roundId ?? null, latest_analysis_id: row.completedRound?.latestAnalysisId ?? null,
    })) : [],
    total: showCompleted ? header.completeRoundCount : 0,
    limit: query.limit ?? Math.max(1, header.completedRows.length),
    offset,
    task_count: header.taskCount,
    incomplete_round_total: incomplete.length,
    incomplete_round_offset: selected ? index : incompleteOffset,
    nearest_incomplete_round: progress,
    scores_updating: header.scoresUpdating,
    scores_stale: header.scoresStale,
    building: header.building ?? false,
  });
}
